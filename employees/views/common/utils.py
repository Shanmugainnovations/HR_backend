from employees.models import Employee
import ast
import os
import hashlib
from pymongo import MongoClient

_MONGO_CLIENT = None

def get_mongo_client():
    """
    Returns a singleton MongoDB client shared across requests in this worker process,
    instead of opening a brand-new connection (with its own handshake/auth) on every call.
    """
    global _MONGO_CLIENT
    if _MONGO_CLIENT is None:
        mongo_uri = os.environ.get("GLOBAL_DB_HOST")
        if mongo_uri:
            _MONGO_CLIENT = MongoClient(mongo_uri)
    return _MONGO_CLIENT

def compute_md5(file_obj):
    """Compute MD5 hash of an uploaded image or file."""
    md5 = hashlib.md5()
    for chunk in file_obj.chunks() if hasattr(file_obj, 'chunks') else iter(lambda: file_obj.read(4096), b""):
        md5.update(chunk)
    file_obj.seek(0)
    return md5.hexdigest()

MAX_FACE_ENCODINGS = 5

def save_or_update_encoding(employee_id, encoding=None, created_by=None, name=None, image_md5=None, encoding_list=None):
    """
    Kept for backward-compatibility with callers saving employee profile data.
    """
    encodings_to_save = (encoding_list or ([encoding] if encoding else []))[:MAX_FACE_ENCODINGS]
    primary_encoding = encodings_to_save[0] if encodings_to_save else encoding

    emp, created = Employee.objects.get_or_create(
        employee_id=employee_id,
        defaults={
            "name": name or "",
            "current_face_encoding": primary_encoding,
            "face_encodings": encodings_to_save,
            "image_md5": image_md5,
            "created_by": created_by
        }
    )

    if not created:
        emp.name = name or emp.name
        emp.face_encodings = encodings_to_save
        if primary_encoding:
            emp.update_encoding(primary_encoding, new_image_md5=image_md5)
        emp.is_active = True
        emp.lastmodified_by = created_by
        emp.save(update_fields=['name', 'lastmodified_by', 'lastmodified_date', 'image_md5', 'is_active', 'face_encodings'])

    return emp


def sync_employee_status(employee_id, is_active):
    """
    Synchronizes employee active status across:
    1. MongoDB backend_diagnostics_user (is_active)
    2. MongoDB backend_diagnostics_profile (employmentStatus = 'Active' / 'Inactive')
    3. SQLite local Employee model (is_active)
    4. Force refreshes attendance face encoding cache.
    """
    import logging
    from datetime import datetime
    logger = logging.getLogger(__name__)

    emp_id_str = str(employee_id).strip()
    is_active_bool = bool(is_active)
    employment_status = 'Active' if is_active_bool else 'Inactive'
    now_utc = datetime.utcnow()

    # 1. Update MongoDB backend_diagnostics_user & backend_diagnostics_profile
    try:
        client = get_mongo_client()
        if client:
            db_name = os.environ.get('GLOBAL_DB_NAME', 'Global')
            db = client[db_name]
            db['backend_diagnostics_user'].update_one(
                {'$or': [{'employeeId': emp_id_str}, {'employee_id': emp_id_str}]},
                {'$set': {'is_active': is_active_bool, 'lastmodified_date': now_utc}}
            )
            db['backend_diagnostics_profile'].update_one(
                {'$or': [{'employeeId': emp_id_str}, {'employee_id': emp_id_str}]},
                {'$set': {'employmentStatus': employment_status, 'lastmodified_date': now_utc}}
            )
    except Exception as mongo_err:
        logger.warning(f"Could not sync Mongo user status for {emp_id_str}: {mongo_err}")

    # 2. Update local SQLite Employee model
    try:
        local_emp = Employee.objects.filter(employee_id=emp_id_str).first()
        if local_emp:
            local_emp.is_active = is_active_bool
            local_emp.save(update_fields=['is_active'])
    except Exception as local_err:
        logger.warning(f"Could not sync local Employee record for {emp_id_str}: {local_err}")

    # 3. Force refresh face encoding cache in attendance view
    try:
        from employees.views.attendance_management.attendance import get_optimized_encodings
        get_optimized_encodings(force_refresh=True)
    except Exception as cache_err:
        logger.warning(f"Could not refresh face encoding cache: {cache_err}")

    return {
        'employee_id': emp_id_str,
        'is_active': is_active_bool,
        'employment_status': employment_status
    }


def to_list(encoding):
    if isinstance(encoding, str):
        return ast.literal_eval(encoding)
    return encoding

import re

def resolve_department_filter(department_input):
    """
    Standardized, robust department resolver for MongoDB and SQL.
    Resolves codes (e.g. 'DEPT008'), names (e.g. 'IT'), SQL IDs ('3'),
    and comma-separated combinations ('DEPT008,DEPT052').
    """
    if not department_input or department_input == 'All':
        return {
            'is_filtered': False,
            'target_terms': set(),
            'mongo_query': {},
            'matching_employee_ids': None,
            'is_match': lambda d: True
        }

    raw_items = [d.strip() for d in str(department_input).split(',') if d.strip() and d.strip() != 'All']
    if not raw_items:
        return {
            'is_filtered': False,
            'target_terms': set(),
            'mongo_query': {},
            'matching_employee_ids': None,
            'is_match': lambda d: True
        }

    # 1. Resolve SQL department IDs if numeric
    from employees.models import Department as SQLDepartment
    numeric_ids = [r for r in raw_items if r.isdigit()]
    sql_names = []
    if numeric_ids:
        try:
            sql_names = list(SQLDepartment.objects.filter(id__in=numeric_ids).values_list('name', flat=True))
        except Exception:
            pass

    search_terms = list(set(raw_items + sql_names))

    # 2. Resolve via MongoDB Departments collection
    db_name = os.environ.get("GLOBAL_DB_NAME", "Global")
    client = get_mongo_client()
    all_target_terms = set(search_terms)

    if client:
        try:
            db = client[db_name]
            dept_col = db['backend_diagnostics_Departments']
            cursor = list(dept_col.find({
                "$or": [
                    {"department_name": {"$in": search_terms}},
                    {"department_code": {"$in": search_terms}}
                ]
            }))
            for doc in cursor:
                if doc.get("department_code"):
                    all_target_terms.add(doc["department_code"])
                if doc.get("department_name"):
                    all_target_terms.add(doc["department_name"])
        except Exception:
            pass

    # 3. Build Mongo regex query
    regex_patterns = []
    for term in all_target_terms:
        pattern = f"(^|,){re.escape(term)}(,|$)"
        regex_patterns.append({"department": {"$regex": pattern, "$options": "i"}})
        regex_patterns.append({"department_name": {"$regex": pattern, "$options": "i"}})

    mongo_query = {"$or": regex_patterns} if regex_patterns else {}

    # 4. Get matching employee IDs from MongoDB profiles
    matching_employee_ids = set()
    if client and mongo_query:
        try:
            db = client[db_name]
            profiles_col = db['backend_diagnostics_profile']
            docs = list(profiles_col.find(mongo_query, {"employeeId": 1}))
            matching_employee_ids = {str(p["employeeId"]) for p in docs if p.get("employeeId")}
        except Exception:
            pass

    # 5. Python matching predicate
    lower_target_terms = {t.lower() for t in all_target_terms}

    def is_match(raw_val):
        if not raw_val:
            return False
        val_str = str(raw_val).lower().strip()
        val_parts = [p.strip() for p in val_str.split(',') if p.strip()]
        for part in val_parts:
            if part in lower_target_terms:
                return True
        return False

    return {
        'is_filtered': True,
        'target_terms': all_target_terms,
        'mongo_query': mongo_query,
        'matching_employee_ids': matching_employee_ids,
        'is_match': is_match
    }


import time
_REF_CACHE = {
    'expires_at': 0,
    'dept_map': {},
    'desig_map': {},
    'shifts_map': {}
}

def get_cached_reference_maps(force_refresh=False):
    """
    Returns cached department, designation, and shifts lookup maps.
    Cached in worker memory for 300 seconds (5 minutes) to avoid repeated Mongo hits.
    """
    global _REF_CACHE
    now = time.time()
    if not force_refresh and _REF_CACHE['expires_at'] > now:
        return _REF_CACHE['dept_map'], _REF_CACHE['desig_map'], _REF_CACHE['shifts_map']

    client = get_mongo_client()
    db_name = os.environ.get("GLOBAL_DB_NAME", "Global")
    dept_map = {}
    desig_map = {}
    shifts_map = {}

    if client:
        try:
            db = client[db_name]
            for d in db['backend_diagnostics_Departments'].find({}, {'_id': 0, 'department_id': 1, 'department_code': 1, 'department_name': 1}):
                c = d.get('department_code')
                n = d.get('department_name')
                i = d.get('department_id')
                if c and n:
                    dept_map[c] = n
                if i is not None and n:
                    dept_map[str(i)] = n
            for dg in db['backend_diagnostics_Designation'].find({'is_active': True}, {'_id': 0, 'Designation_code': 1, 'designation': 1}):
                c = dg.get('Designation_code')
                n = dg.get('designation')
                if c and n:
                    desig_map[c] = n
        except Exception:
            pass

    try:
        from employees.models import Shift
        for s in Shift.objects.all():
            shifts_map[s.id] = s
    except Exception:
        pass

    _REF_CACHE = {
        'expires_at': now + 300,
        'dept_map': dept_map,
        'desig_map': desig_map,
        'shifts_map': shifts_map
    }
    return dept_map, desig_map, shifts_map


def get_inactive_employee_ids():
    """
    Returns a set of employee IDs (strings) that are marked as inactive/disabled
    across backend_diagnostics_user, employees_employee, and employee profiles in Global and HR databases.
    """
    inactive_ids = set()
    client = get_mongo_client()
    if client:
        try:
            global_db_name = os.environ.get("GLOBAL_DB_NAME", "Global")
            hr_db_name = os.environ.get("GLOBAL_DB_NAME_HR", "HR")
            
            # 1. Global db checks
            db_global = client[global_db_name]
            if 'backend_diagnostics_user' in db_global.list_collection_names():
                for d in db_global['backend_diagnostics_user'].find({'is_active': False}, {'employeeId': 1, 'employee_id': 1, '_id': 0}):
                    eid = str(d.get('employeeId') or d.get('employee_id') or '').strip()
                    if eid:
                        inactive_ids.add(eid)

            if 'employees_employee' in db_global.list_collection_names():
                for d in db_global['employees_employee'].find({'is_active': False}, {'employee_id': 1, '_id': 0}):
                    eid = str(d.get('employee_id') or '').strip()
                    if eid:
                        inactive_ids.add(eid)

            for prof_col_name in ['backend_diagnostics_employee_profile', 'backend_diagnostics_profile']:
                if prof_col_name in db_global.list_collection_names():
                    for d in db_global[prof_col_name].find({
                        '$or': [
                            {'is_active': False},
                            {'status': {'$in': ['Inactive', 'inactive', 'Disabled', 'disabled', 'Resigned', 'resigned', 'Left', 'left']}}
                        ]
                    }, {'employeeId': 1, '_id': 0}):
                        eid = str(d.get('employeeId') or '').strip()
                        if eid:
                            inactive_ids.add(eid)

            # 2. HR db checks
            if hr_db_name in client.list_database_names():
                db_hr = client[hr_db_name]
                if 'employees_employee' in db_hr.list_collection_names():
                    for d in db_hr['employees_employee'].find({'is_active': False}, {'employee_id': 1, '_id': 0}):
                        eid = str(d.get('employee_id') or '').strip()
                        if eid:
                            inactive_ids.add(eid)
        except Exception:
            pass
    return inactive_ids


def get_active_user_employee_ids():
    """
    Returns a set of employee IDs (strings) where is_active is explicitly True
    in backend_diagnostics_user across Global database and Django User model.
    """
    active_ids = set()
    client = get_mongo_client()
    if client:
        try:
            global_db_name = os.environ.get("GLOBAL_DB_NAME", "Global")
            db_global = client[global_db_name]
            if 'backend_diagnostics_user' in db_global.list_collection_names():
                for d in db_global['backend_diagnostics_user'].find(
                    {
                        '$or': [
                            {'is_active': True},
                            {'is_active': 'true'},
                            {'is_active': 'True'},
                            {'is_active': 1}
                        ]
                    },
                    {'employeeId': 1, 'employee_id': 1, '_id': 0}
                ):
                    eid = str(d.get('employeeId') or d.get('employee_id') or '').strip()
                    if eid:
                        active_ids.add(eid)
        except Exception:
            pass
    try:
        from employees.models import user as UserModel
        for eid in UserModel.objects.filter(is_active=True).values_list('employeeId', flat=True):
            if eid:
                active_ids.add(str(eid).strip())
    except Exception:
        pass
    return active_ids


def _extract_all_roles_from_profile(prof):
    """Returns a set of all uppercase role codes (primaryRole + additionalRoles) on a profile."""
    if not prof:
        return set()
    roles = set()
    if prof.get('primaryRole'):
        roles.add(str(prof.get('primaryRole')).strip().upper())
    add_r = prof.get('additionalRoles')
    if isinstance(add_r, list):
        for r in add_r:
            if r:
                roles.add(str(r).strip().upper())
    elif add_r:
        roles.add(str(add_r).strip().upper())
    return roles


def _extract_hr_role_from_profile(prof):
    """Extracts the highest-precedence HR role code from a Global.backend_diagnostics_profile doc."""
    if not prof:
        return ''
    roles = []
    if prof.get('primaryRole'):
        roles.append(str(prof.get('primaryRole')).strip().upper())
    add_r = prof.get('additionalRoles')
    if isinstance(add_r, list):
        roles.extend([str(r).strip().upper() for r in add_r if r])
    elif add_r:
        roles.append(str(add_r).strip().upper())

    if 'SD-R-HR' in roles:
        return 'SD-R-HR'
    if 'HR-R-AVP' in roles:
        return 'HR-R-AVP'
    if 'HR-R-HOD' in roles:
        return 'HR-R-HOD'
    if 'HR-R-INC' in roles:
        return 'HR-R-INC'
    if 'HR-R-EMP' in roles:
        return 'HR-R-EMP'
    return ''


def _is_profile_active(prof):
    if not prof:
        return False
    if prof.get('is_active') is False:
        return False
    p_status = str(prof.get('status') or '').strip().lower()
    if p_status in ['inactive', 'disabled', 'resigned', 'left']:
        return False
    return True


def get_profile_hr_role_and_depts(employee_id, db=None):
    """
    Single source of truth: fetches HR role and assigned_departments directly from
    Global.backend_diagnostics_profile (primaryRole / additionalRoles / assigned_departments / department).
    """
    emp_id = str(employee_id or '').strip()
    if not emp_id:
        return None
    if db is None:
        client = get_mongo_client()
        if not client:
            return None
        db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]

    prof = db['backend_diagnostics_profile'].find_one(
        {'$or': [{'employeeId': emp_id}, {'employeeName': emp_id}]},
        {'_id': 0, 'employeeId': 1, 'employeeName': 1, 'primaryRole': 1, 'additionalRoles': 1,
         'department': 1, 'assigned_departments': 1, 'is_active': 1, 'status': 1}
    )
    if not prof:
        return None

    role = _extract_hr_role_from_profile(prof)
    assigned = str(prof.get('assigned_departments') or '').strip()
    home_dept = str(prof.get('department') or '').strip()
    effective_depts = assigned if assigned and assigned.lower() not in ['none', 'unassigned'] else home_dept
    return {
        'employee_id': str(prof.get('employeeId') or emp_id).strip(),
        'name': prof.get('employeeName') or emp_id,
        'role': role,
        'department': home_dept,
        'assigned_departments': assigned,
        'effective_departments': effective_depts,
        'is_active': _is_profile_active(prof),
        'profile': prof,
    }


def get_department_hr_approvers(dept_key, db=None):
    """
    Finds active HR Incharges (HR-R-INC) and HR HODs (HR-R-HOD) for a department
    directly from Global.backend_diagnostics_profile.
    """
    if not dept_key:
        return {'has_incharge': False, 'has_hod': False, 'has_avp': False, 'incharges': [], 'hods': [], 'avps': []}

    if db is None:
        client = get_mongo_client()
        if not client:
            return {'has_incharge': False, 'has_hod': False, 'has_avp': False, 'incharges': [], 'hods': [], 'avps': []}
        db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]

    resolved_info = resolve_department_filter(dept_key)
    is_dept_match = resolved_info['is_match']

    approver_docs = list(db['backend_diagnostics_profile'].find({
        '$or': [
            {'primaryRole': {'$in': ['HR-R-INC', 'HR-R-HOD', 'HR-R-AVP']}},
            {'additionalRoles': {'$in': ['HR-R-INC', 'HR-R-HOD', 'HR-R-AVP']}}
        ]
    }, {'_id': 0, 'employeeId': 1, 'employeeName': 1, 'primaryRole': 1, 'additionalRoles': 1,
        'department': 1, 'assigned_departments': 1, 'is_active': 1, 'status': 1}))

    incharges = []
    hods = []
    avps = []
    for prof in approver_docs:
        if not _is_profile_active(prof):
            continue
        all_roles = _extract_all_roles_from_profile(prof)
        hr_role = _extract_hr_role_from_profile(prof)

        raw_assigned = str(prof.get('assigned_departments') or '').strip()
        raw_home = str(prof.get('department') or '').strip()
        dept_source = raw_assigned if raw_assigned and raw_assigned.lower() not in ['none', 'unassigned'] else raw_home

        if 'HR-R-AVP' in all_roles:
            # AVP may be assigned to specific depts or oversee all depts if assigned_departments is empty
            if not raw_assigned or raw_assigned.lower() in ['none', 'unassigned', 'all'] or is_dept_match(dept_source) or is_dept_match(raw_home):
                avps.append(prof)

        if not (is_dept_match(dept_source) or is_dept_match(raw_home)):
            continue

        # Check explicit HR-R-HOD / HR-R-INC in all_roles so an Admin who is also HR HOD (e.g. 60401) is still detected
        if 'HR-R-HOD' in all_roles or hr_role == 'HR-R-HOD':
            hods.append(prof)
        elif 'HR-R-INC' in all_roles or hr_role == 'HR-R-INC':
            incharges.append(prof)

    return {
        'has_incharge': len(incharges) > 0,
        'has_hod': len(hods) > 0,
        'has_avp': len(avps) > 0,
        'incharges': incharges,
        'hods': hods,
        'avps': avps,
    }


def get_request_user_hod_departments(request):
    """
    Identifies if the requester is an HOD, and returns:
    (is_hod, list_of_assigned_department_names)
    If Admin, HR, or non-HOD, returns (False, []).
    """
    ctx = get_request_user_approval_context(request)
    if ctx['is_admin'] or not (ctx['is_hod'] or ctx['is_incharge'] or ctx['is_avp']):
        return False, []
    return True, ctx['assigned_departments']


def get_request_user_approval_context(request):
    """
    Identifies the requester's role in the 3-Tier approval hierarchy (AVP > HOD > Incharge > Employee)
    directly from Global.backend_diagnostics_profile and JWT allowed-actions.
    Returns dict:
    {
        'employee_id': str,
        'user': SimpleNamespace/Register or None,
        'role_str': str,
        'is_avp': bool,
        'is_hod': bool,
        'is_incharge': bool,
        'is_admin': bool,
        'assigned_departments': list_of_names
    }
    """
    from types import SimpleNamespace
    from employees.models import Register
    from django.db.models import Q

    auth_user_id = (
        request.headers.get('auth-user-id') or
        request.headers.get('X-Employee-ID') or
        request.headers.get('auth_user_id') or
        request.GET.get('auth_user_id') or
        request.GET.get('userId') or
        request.GET.get('employee_id') or
        (getattr(request.user, 'employee_id', None) if hasattr(request, 'user') else None) or
        (getattr(request.user, 'username', None) if hasattr(request, 'user') else None)
    )

    if not auth_user_id:
        auth_header = request.headers.get('Authorization') or request.META.get('HTTP_AUTHORIZATION')
        if auth_header:
            from employees.token_utils import decode_employee_token
            payload = decode_employee_token(auth_header)
            if payload:
                auth_user_id = payload.get('employee_id') or payload.get('aud') or payload.get('sub')

    role_header = (
        request.headers.get('User-Role') or
        request.headers.get('X-User-Role') or
        request.headers.get('Editor-Role') or
        request.headers.get('Role') or
        request.headers.get('role') or
        request.GET.get('role') or
        ''
    ).strip().upper()

    HR_ADMIN_ROLES = {'SD-R-HR', 'HR-ADMIN', 'ADMIN'}
    HR_AVP_ROLES = {'HR-R-AVP', 'AVP'}
    HR_HOD_ROLES = {'HR-R-HOD', 'HOD'}
    HR_INC_ROLES = {'HR-R-INC', 'INCHARGE', 'INC'}

    user = None
    role_str = role_header
    token_actions = []
    auth_header = request.headers.get('Authorization') or request.META.get('HTTP_AUTHORIZATION')
    if auth_header:
        from employees.token_utils import decode_employee_token
        payload = decode_employee_token(auth_header)
        if payload:
            raw_actions = payload.get('allowed-actions') or payload.get('allowed_actions') or []
            if isinstance(raw_actions, list):
                token_actions = [str(a).strip().upper() for a in raw_actions if a]

    prof_info = get_profile_hr_role_and_depts(auth_user_id) if auth_user_id else None
    if prof_info:
        auth_user_id = prof_info['employee_id']
        if prof_info['role']:
            role_str = prof_info['role']
        user = SimpleNamespace(
            employee_id=prof_info['employee_id'],
            name=prof_info['name'],
            role=role_str,
            department=prof_info['department'],
            assigned_departments=prof_info['assigned_departments'],
        )
    elif auth_user_id:
        # Fallback to Register only for pure system accounts without a Global profile
        user = Register.objects.filter(
            Q(employee_id=str(auth_user_id).strip()) | Q(name=str(auth_user_id).strip())
        ).order_by('-id').first()
        if user and user.role:
            role_str = str(user.role).strip().upper()

    # Role priority: Global profile HR role (when present) or explicit token allowed-actions
    if prof_info and prof_info['role'] in (HR_ADMIN_ROLES | HR_AVP_ROLES | HR_HOD_ROLES | HR_INC_ROLES):
        is_admin = role_str in HR_ADMIN_ROLES
        is_avp = role_str in HR_AVP_ROLES and not is_admin
        is_hod = role_str in HR_HOD_ROLES and not is_admin and not is_avp
        is_incharge = role_str in HR_INC_ROLES and not is_admin and not is_avp and not is_hod
    elif token_actions:
        if 'SD-R-HR' in token_actions:
            is_avp, is_hod, is_incharge, is_admin = False, False, False, True
        elif 'HR-R-AVP' in token_actions:
            is_avp, is_hod, is_incharge, is_admin = True, False, False, False
        elif 'HR-R-HOD' in token_actions:
            is_avp, is_hod, is_incharge, is_admin = False, True, False, False
        elif 'HR-R-INC' in token_actions:
            is_avp, is_hod, is_incharge, is_admin = False, False, True, False
        else:
            is_avp, is_hod, is_incharge, is_admin = False, False, False, False
    else:
        is_avp = role_str in HR_AVP_ROLES
        is_hod = role_str in HR_HOD_ROLES and not is_avp
        is_incharge = role_str in HR_INC_ROLES and not is_avp and not is_hod
        is_admin = role_str in HR_ADMIN_ROLES and not (is_avp or is_hod or is_incharge)

    assigned_names = []
    assigned_raw = ''
    if prof_info:
        assigned_raw = prof_info['effective_departments']
    elif user:
        assigned_raw = getattr(user, 'assigned_departments', '') or getattr(user, 'department', '') or ''
        if str(assigned_raw).strip() in ['Unassigned', '', 'None']:
            assigned_raw = ''

    if assigned_raw:
        resolved = resolve_department_filter(assigned_raw)
        dept_map, _, _ = get_cached_reference_maps()
        names = set()
        for term in resolved.get('target_terms', []):
            if term in dept_map:
                names.add(dept_map[term])
            elif not term.upper().startswith('DEPT'):
                names.add(term)
        assigned_names = sorted(list(names))

    return {
        'employee_id': str(auth_user_id) if auth_user_id else '',
        'user': user,
        'role_str': role_str,
        'is_avp': is_avp,
        'is_hod': is_hod,
        'is_incharge': is_incharge,
        'is_admin': is_admin,
        'assigned_departments': assigned_names
    }


def _is_payload_hr_admin(payload):
    """Strictly checks whether a decoded JWT payload represents an HR Admin (SD-R-HR)."""
    if not payload or not isinstance(payload, dict):
        return None
    actions = payload.get('allowed-actions') or payload.get('allowed_actions') or []
    if isinstance(actions, list) and actions:
        norm_actions = {str(a).strip().upper() for a in actions if a}
        return 'SD-R-HR' in norm_actions
    role = str(payload.get('role') or payload.get('primaryRole') or '').strip().upper()
    if role:
        return role in {'SD-R-HR', 'HR-ADMIN', 'ADMIN'}
    return None


def is_admin_user(request):
    """
    Returns True if the request is made by an HR Admin user (strictly SD-R-HR / HR-ADMIN / normalized Admin).
    Returns False for non-HR module admins (e.g. SD-R-ADMIN, MDC-R-ADM, SIN-R-ADM, ST-R-A),
    AVP, HOD, Incharge, or regular employees (including HR-R-EMP).
    Supports JWT tokens and auth headers passed via query parameters (for browser window.open file downloads).
    """
    HR_ADMIN_ROLES = {'SD-R-HR', 'HR-ADMIN', 'ADMIN'}
    HR_SUPERVISOR_ROLES = {'HR-R-AVP', 'AVP', 'HR-R-HOD', 'HOD', 'HR-R-INC', 'INCHARGE', 'INC'}

    # Check token from GET parameter if header is missing
    token = request.GET.get('token') or request.GET.get('auth_token') or request.GET.get('jwt')
    if token:
        from employees.token_utils import decode_employee_token
        payload = decode_employee_token(token)
        token_result = _is_payload_hr_admin(payload)
        if token_result is not None:
            return token_result

    ctx = get_request_user_approval_context(request)
    if ctx['is_avp'] or ctx['is_hod'] or ctx['is_incharge']:
        return False
    if ctx['is_admin']:
        return True

    role_val = (
        request.headers.get('Editor-Role') or
        request.headers.get('editor-role') or
        request.headers.get('X-User-Role') or
        request.headers.get('x-user-role') or
        request.headers.get('X-Role') or
        request.headers.get('Role') or
        request.headers.get('role') or
        request.headers.get('User-Role') or
        request.GET.get('role') or
        request.GET.get('user_role') or
        request.GET.get('editorRole') or
        (request.data.get('editorRole') if hasattr(request, 'data') and isinstance(request.data, dict) else '') or
        ''
    ).strip().upper()

    if role_val in HR_SUPERVISOR_ROLES:
        return False

    auth_header = request.headers.get('Authorization') or request.META.get('HTTP_AUTHORIZATION')
    if auth_header:
        from employees.token_utils import decode_employee_token
        payload = decode_employee_token(auth_header)
        header_result = _is_payload_hr_admin(payload)
        if header_result is not None:
            return header_result

    auth_user_id = (
        request.headers.get('auth-user-id') or
        request.headers.get('X-Employee-ID') or
        request.headers.get('auth_user_id') or
        request.GET.get('auth_user_id') or
        request.GET.get('auth-user-id') or
        request.GET.get('userId') or
        request.GET.get('employee_id') or
        (getattr(request.user, 'employee_id', None) if hasattr(request, 'user') else None)
    )
    if auth_user_id:
        prof_info = get_profile_hr_role_and_depts(auth_user_id)
        if prof_info:
            return prof_info['role'] in HR_ADMIN_ROLES
        from employees.models import Register
        user = Register.objects.filter(employee_id=str(auth_user_id).strip()).first()
        if user:
            reg_role = str(user.role or '').strip().upper()
            return reg_role in HR_ADMIN_ROLES

    if role_val in HR_ADMIN_ROLES:
        return True

    return False


# ==============================================================================
# Canonical Hospital Attendance Cycle Helpers (26th of prev month to 25th)
# ==============================================================================

def resolve_cycle_range(target_month=None, from_date_in=None, to_date_in=None, cycle='hospital'):
    """
    Resolves start_date and end_date for an attendance month cycle.
    Organization standard cycle is 26th of previous month to 25th of target month.
    Returns: (target_month, from_str, to_str, period_key)
    """
    from datetime import datetime, date

    if from_date_in and to_date_in:
        from_str = str(from_date_in).strip()
        to_str = str(to_date_in).strip()
        t_month = target_month or to_str[:7]
        return t_month, from_str, to_str, f"{from_str}_{to_str}"

    if not target_month:
        # If no month specified, determine active cycle from current IST date
        return get_current_active_cycle()

    try:
        parts = str(target_month).strip().split('-')
        y, m = int(parts[0]), int(parts[1])
    except Exception:
        now = datetime.now()
        y, m = now.year, now.month
        target_month = f"{y:04d}-{m:02d}"

    if m == 1:
        prev_y, prev_m = y - 1, 12
    else:
        prev_y, prev_m = y, m - 1

    from_str = f"{prev_y:04d}-{prev_m:02d}-26"
    to_str = f"{y:04d}-{m:02d}-25"
    period_key = f"{from_str}_{to_str}"

    return target_month, from_str, to_str, period_key


def get_cycle_for_date(date_val):
    """
    Given a date (str 'YYYY-MM-DD' or date/datetime), determines which attendance cycle it belongs to.
    Rule: Days 26 to month-end belong to the NEXT month's cycle.
          Days 1 to 25 belong to the CURRENT month's cycle.
    Returns: (cycle_target_month, cycle_from_str, cycle_to_str)
    """
    from datetime import datetime, date

    if isinstance(date_val, (datetime, date)):
        y = date_val.year
        m = date_val.month
        d = date_val.day
    else:
        parts = str(date_val).strip()[:10].split('-')
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])

    if d >= 26:
        # Belongs to next month cycle
        if m == 12:
            target_y, target_m = y + 1, 1
        else:
            target_y, target_m = y, m + 1
    else:
        target_y, target_m = y, m

    target_month_str = f"{target_y:04d}-{target_m:02d}"
    _, from_str, to_str, _ = resolve_cycle_range(target_month_str)
    return target_month_str, from_str, to_str


def get_current_active_cycle():
    """
    Returns the currently active attendance cycle based on today's date in IST.
    If today is >= 26th: the active working cycle target month is NEXT month.
    If today is <= 25th: the active working cycle target month is CURRENT month.
    Returns: (target_month, from_str, to_str, period_key)
    """
    from datetime import datetime
    import pytz

    ist_tz = pytz.timezone('Asia/Kolkata')
    now = datetime.now(ist_tz).date()
    target_month, from_str, to_str = get_cycle_for_date(now)
    return target_month, from_str, to_str, f"{from_str}_{to_str}"


def get_cycle_dates_list(target_month=None, from_date_in=None, to_date_in=None):
    """
    Returns a list of datetime.date objects for every day in the cycle range.
    """
    from datetime import datetime, timedelta

    _, from_str, to_str, _ = resolve_cycle_range(target_month, from_date_in, to_date_in)
    start_d = datetime.strptime(from_str, "%Y-%m-%d").date()
    end_d = datetime.strptime(to_str, "%Y-%m-%d").date()

    dates = []
    curr = start_d
    while curr <= end_d:
        dates.append(curr)
        curr += timedelta(days=1)
    return dates




