import os
from employees.permissions import HasRoleAndDataPermission
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from employees.models import LeaveRequest, Employee, Shift, EmployeeShiftSchedule, LeaveType, Register
from employees.serializers import LeaveTypeSerializer
from employees.views.authentication.auth import resolve_department_names
from employees.views.common.utils import resolve_department_filter
from django.utils import timezone
from datetime import datetime, timedelta

def resolve_leave_department(leave_obj, reg_map=None, dept_map=None, prof_dept_map=None):
    eid = str(getattr(leave_obj, 'employee_id', '')).strip()
    prof_dept = prof_dept_map.get(eid) if prof_dept_map else ''
    raw_dept = prof_dept or getattr(leave_obj, 'department', '') or getattr(leave_obj, 'department_id', '')
    if (not raw_dept or str(raw_dept).strip() == '') and reg_map:
        raw_dept = reg_map.get(eid, '')
    
    if not raw_dept:
        return "General"
    
    if dept_map is not None:
        parts = [p.strip() for p in str(raw_dept).split(',') if p.strip()]
        resolved = ",".join([dept_map.get(p, p) for p in parts])
    else:
        resolved = resolve_department_names(str(raw_dept))
    if not resolved or resolved == "Unassigned":
        return str(raw_dept) if not str(raw_dept).upper().startswith("DEPT") else "General"
    return resolved


def _get_profile_dept_map(emp_ids):
    """Fetch each employee's primary profile department from Global.backend_diagnostics_profile."""
    clean_ids = list({str(e).strip() for e in (emp_ids or []) if str(e or '').strip()})
    if not clean_ids:
        return {}
    dept_by_emp = {}
    try:
        from employees.views.common.utils import get_mongo_client
        client = get_mongo_client()
        if client:
            global_db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
            for p in global_db['backend_diagnostics_profile'].find(
                {'employeeId': {'$in': clean_ids}},
                {'employeeId': 1, 'department': 1}
            ):
                eid = str(p.get('employeeId', '')).strip()
                pdept = str(p.get('department') or '').strip()
                if eid and pdept:
                    dept_by_emp[eid] = pdept
    except Exception:
        pass
    return dept_by_emp


def _get_leave_year_for_date(d=None):
    """
    Returns the leave cycle year for a date (cycle runs Dec 26 .. Dec 25).
    Dates from Dec 26..Dec 31 belong to year + 1 (e.g., Dec 26, 2026 -> 2027).
    """
    from datetime import date as _date
    if d is None:
        d = _date.today()
    elif hasattr(d, 'date'):
        d = d.date()
    return d.year + 1 if (d.month == 12 and d.day >= 26) else d.year


def _get_leave_year_bounds(yr):
    """
    Returns inclusive (yr_start, yr_end) date bounds for a leave cycle year:
    Dec 26 (yr - 1) .. Dec 25 (yr).
    For year 2026, applies the Nov 26, 2026 cutoff (Nov 25 baseline is already in Excel).
    """
    from datetime import date as _date
    yr_start = _date(yr - 1, 12, 26)
    if yr == 2026:
        yr_start = max(yr_start, _date(2026, 11, 26))
    yr_end = _date(yr, 12, 25)
    return yr_start, yr_end


def _split_leave_days_by_year(start_date, end_date):
    """
    Splits a leave's inclusive [start_date, end_date] into {leave_cycle_year: days}.
    Leave cycle year runs Dec 26 (yr - 1) .. Dec 25 (yr).
    For year 2026, applies the Nov 26, 2026 cutoff (Nov 25 baseline is already in Excel).
    """
    if not start_date and not end_date:
        return {}
    s_d = start_date.date() if hasattr(start_date, 'date') else start_date
    e_d = end_date.date() if hasattr(end_date, 'date') else (end_date or s_d)
    if not s_d:
        s_d = e_d
    if e_d < s_d:
        return {}

    start_yr = _get_leave_year_for_date(s_d)
    end_yr = _get_leave_year_for_date(e_d)
    per_year = {}
    for yr in range(start_yr, end_yr + 1):
        yr_start, yr_end = _get_leave_year_bounds(yr)
        eff_s = max(s_d, yr_start)
        eff_e = min(e_d, yr_end)
        if eff_e >= eff_s:
            per_year[yr] = float((eff_e - eff_s).days + 1)
    return per_year

@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def leave_type_list_create(request):

    if request.method == 'GET':
        leave_types = LeaveType.objects.all().order_by('name')
        serializer = LeaveTypeSerializer(leave_types, many=True)
        return Response(serializer.data)

    elif request.method == 'POST':
        serializer = LeaveTypeSerializer(data=request.data)
        if serializer.is_valid():
            from employees.models import extract_actor_id
            actor_id = extract_actor_id(request)
            lt = serializer.save(created_by=actor_id, lastmodified_by=actor_id)
            print(f"🔑 AUDIT SAVED -> LeaveType CreatedBy: {lt.created_by}")
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def leave_type_detail(request, pk):
    try:
        try:
            leave_type = LeaveType.objects.get(pk=int(pk))
        except (ValueError, TypeError):
            leave_type = LeaveType.objects.get(pk=pk)
    except LeaveType.DoesNotExist:
        return Response({'error': 'Leave type not found'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        serializer = LeaveTypeSerializer(leave_type)
        return Response(serializer.data)

    elif request.method == 'PUT':
        serializer = LeaveTypeSerializer(leave_type, data=request.data, partial=True)
        if serializer.is_valid():
            lt = serializer.save()
            lt.save_with_audit(request)
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        leave_type.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

def _resolve_next_leave_status(employee_id, dept_key, ctx=None, request=None):
    """
    Determines the hierarchical approval status (Pending AVP / Pending HOD / Pending Incharge)
    for an applicant using Global.backend_diagnostics_profile as single source of truth.
    """
    from employees.views.common.utils import (
        get_request_user_approval_context,
        get_profile_hr_role_and_depts,
        get_department_hr_approvers,
        get_mongo_client,
        _extract_all_roles_from_profile,
    )
    if ctx is None and request is not None:
        ctx = get_request_user_approval_context(request)
    ctx = ctx or {}
    caller_id = str(ctx.get('employee_id') or '').strip()
    is_self_request = (not caller_id) or (caller_id == str(employee_id).strip())

    prof_info = get_profile_hr_role_and_depts(employee_id)
    applicant_role = ((prof_info.get('role') if prof_info else '') or '').strip().upper()
    all_roles = set()
    try:
        mclient = get_mongo_client()
        if mclient:
            mdb = mclient[os.environ.get('GLOBAL_DB_NAME', 'Global')]
            pdoc = mdb['backend_diagnostics_profile'].find_one(
                {'$or': [{'employeeId': str(employee_id).strip()}, {'employee_id': str(employee_id).strip()}]},
                {'_id': 0, 'primaryRole': 1, 'additionalRoles': 1}
            )
            all_roles = _extract_all_roles_from_profile(pdoc)
    except Exception:
        pass

    if not applicant_role:
        try:
            reg = Register.objects.filter(employee_id=str(employee_id).strip()).first()
            if reg and getattr(reg, 'role', None):
                applicant_role = str(reg.role).strip().upper()
        except Exception:
            pass

    if is_self_request and applicant_role not in {'HR-R-AVP', 'HR-R-HOD', 'HR-R-INC'}:
        requester_role = str(
            ctx.get('role_str') or
            (request.data.get('role') if request else '') or
            (request.headers.get('User-Role') if request else '') or
            (request.headers.get('X-User-Role') if request else '') or
            applicant_role
        ).strip().upper()
    else:
        requester_role = applicant_role

    approvers_info = get_department_hr_approvers(dept_key) if dept_key else {'has_incharge': False, 'has_hod': False, 'has_avp': False}
    has_incharge = approvers_info.get('has_incharge', False)
    has_hod = approvers_info.get('has_hod', False)
    has_avp = approvers_info.get('has_avp', False)

    is_applicant_avp = ('HR-R-AVP' in all_roles) or requester_role in {'HR-R-AVP', 'AVP'} or (is_self_request and ctx.get('is_avp'))
    is_applicant_hod = ('HR-R-HOD' in all_roles) or requester_role in {'HR-R-HOD', 'HOD'} or (is_self_request and ctx.get('is_hod'))
    is_applicant_inc = ('HR-R-INC' in all_roles) or requester_role in {'HR-R-INC', 'INCHARGE', 'INC'} or (is_self_request and ctx.get('is_incharge'))

    if is_applicant_avp:
        return 'Pending Admin'
    if is_applicant_hod:
        return 'Pending AVP' if has_avp else 'Pending Admin'
    if is_applicant_inc:
        if has_hod:
            return 'Pending HOD'
        return 'Pending AVP' if has_avp else 'Pending Admin'
    if has_incharge:
        return 'Pending Incharge'
    if has_hod:
        return 'Pending HOD'
    if has_avp:
        return 'Pending AVP'
    return 'Pending Admin'


def _fmt_ist_dt(dt_val):
    if not dt_val:
        return None
    try:
        import pytz
        ist_tz = pytz.timezone('Asia/Kolkata')
        if hasattr(dt_val, 'tzinfo') and dt_val.tzinfo is None:
            dt_val = pytz.UTC.localize(dt_val)
        if hasattr(dt_val, 'astimezone'):
            return dt_val.astimezone(ist_tz).strftime('%d %b %Y, %I:%M %p')
        return str(dt_val)
    except Exception:
        return str(dt_val)


def _serialize_leave_item(l, dept_val, prof_map=None):
    """Uniform serializer for LeaveRequest across my_leaves, pending_leaves, leave_history, handover_requests."""
    eid = str(l.employee_id).strip()
    fallback_name = (prof_map or {}).get(eid) or f"Employee #{l.employee_id}"
    applied_on = getattr(l, 'applied_on', None)
    handover_date = getattr(l, 'handover_date', None)
    incharge_date = getattr(l, 'incharge_date', None)
    hod_date = getattr(l, 'hod_date', None)
    avp_date = getattr(l, 'avp_date', None)
    return {
        "id": l.id,
        "employee_id": l.employee_id,
        "employee_name": l.employee_name or fallback_name,
        "department": dept_val,
        "department_code": l.department_id or l.department,
        "start_date": l.start_date,
        "end_date": l.end_date,
        "days_requested": (l.end_date - l.start_date).days + 1 if (l.start_date and l.end_date) else 1,
        "leave_type": l.leave_type,
        "reason": l.reason,
        "status": l.status,
        "applied_on": applied_on,
        "applied_on_str": _fmt_ist_dt(applied_on),
        "reviewed_by_name": l.reviewed_by_name,
        "handover_emp_id": getattr(l, 'handover_emp_id', None),
        "handover_emp_name": getattr(l, 'handover_emp_name', None),
        "handover_action": getattr(l, 'handover_action', None),
        "handover_remarks": getattr(l, 'handover_remarks', None),
        "handover_date": handover_date,
        "handover_date_str": _fmt_ist_dt(handover_date),
        "incharge_id": getattr(l, 'incharge_id', None),
        "incharge_name": getattr(l, 'incharge_name', None),
        "incharge_action": getattr(l, 'incharge_action', None),
        "incharge_remarks": getattr(l, 'incharge_remarks', None),
        "incharge_date": incharge_date,
        "incharge_date_str": _fmt_ist_dt(incharge_date),
        "hod_id": getattr(l, 'hod_id', None),
        "hod_name": getattr(l, 'hod_name', None),
        "hod_action": getattr(l, 'hod_action', None),
        "hod_remarks": getattr(l, 'hod_remarks', None),
        "hod_date": hod_date,
        "hod_date_str": _fmt_ist_dt(hod_date),
        "avp_id": getattr(l, 'avp_id', None),
        "avp_name": getattr(l, 'avp_name', None),
        "avp_action": getattr(l, 'avp_action', None),
        "avp_remarks": getattr(l, 'avp_remarks', None),
        "avp_date": avp_date,
        "avp_date_str": _fmt_ist_dt(avp_date),
        "admin_remarks": getattr(l, 'admin_remarks', None),
    }


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def apply_leave(request):
    try:
        employee_id = getattr(request, 'authenticated_employee_id', None) or request.data.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee ID is required"}, status=400)
            
        reg = Register.objects.filter(employee_id=str(employee_id).strip()).first()
        emp_name = None
        raw_dept = None
        raw_dept_id = None

        # Prefer Global.backend_diagnostics_profile as single source of truth for name & department
        try:
            from employees.views.common.utils import get_mongo_client
            client = get_mongo_client()
            if client:
                global_db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                prof = global_db['backend_diagnostics_profile'].find_one(
                    {'$or': [{'employeeId': str(employee_id).strip()}, {'employee_id': str(employee_id).strip()}]}
                )
                if prof:
                    emp_name = prof.get('employeeName') or prof.get('name') or f"{prof.get('firstName', '')} {prof.get('lastName', '')}".strip()
                    raw_dept = prof.get('department')
                    raw_dept_id = prof.get('department')
        except Exception:
            pass

        if not emp_name:
            emp_name = request.data.get('employee_name') or (reg.name if reg else None)
        if not raw_dept:
            raw_dept = request.data.get('department') or (reg.department if reg else None)
        if not raw_dept_id:
            raw_dept_id = request.data.get('department_id') or (reg.department if reg else None)

        dept_name = resolve_department_names(raw_dept) if raw_dept else ""
        if not dept_name or dept_name == "Unassigned":
            dept_name = resolve_department_names(raw_dept_id) if raw_dept_id else ""
        if not dept_name or dept_name == "Unassigned":
            dept_name = raw_dept or "General"

        # Handover / Substitute Employee (mandatory pre-approval step before management hierarchy)
        handover_emp_id = str(request.data.get('handover_emp_id') or '').strip()
        handover_emp_name = str(request.data.get('handover_emp_name') or '').strip()
        handover_action = None

        if not handover_emp_id:
            return Response({"error": "Please select a Handover / Substitute employee before submitting a leave request."}, status=400)

        if handover_emp_id:
            if handover_emp_id == str(employee_id).strip():
                return Response({"error": "You cannot assign yourself as your handover employee."}, status=400)
            from employees.views.common.utils import get_profile_hr_role_and_depts
            ho_prof = get_profile_hr_role_and_depts(handover_emp_id)
            if not ho_prof or not ho_prof.get('is_active', True):
                return Response({"error": f"Assigned handover employee ({handover_emp_id}) was not found or is inactive."}, status=400)
            handover_emp_id = ho_prof['employee_id']
            handover_emp_name = ho_prof['name'] or handover_emp_name or handover_emp_id
            handover_action = 'Pending'
            initial_status = 'Pending Handover'
        else:
            dept_key = raw_dept_id or raw_dept
            initial_status = _resolve_next_leave_status(employee_id, dept_key, request=request)

        start_str = request.data.get('start_date')
        end_str = request.data.get('end_date')

        # Validate past / future date policy from mobile config
        try:
            from employees.views.mobile_app.config import get_active_mobile_config
            cfg = get_active_mobile_config()
            
            if start_str:
                from datetime import datetime, date
                if isinstance(start_str, str):
                    start_d = datetime.strptime(start_str[:10], '%Y-%m-%d').date()
                elif isinstance(start_str, (datetime, date)):
                    start_d = start_str if isinstance(start_str, date) else start_str.date()
                else:
                    start_d = None

                if start_d:
                    today_d = date.today()
                    if start_d < today_d:
                        if not cfg.get('allow_past_date_leaves', True):
                            return Response({"error": "Backdated leave requests are currently disabled by policy."}, status=400)
                        max_past = int(cfg.get('max_past_leave_days', 7) or 7)
                        days_diff = (today_d - start_d).days
                        if days_diff > max_past:
                            return Response({"error": f"Cannot apply for leave more than {max_past} days in the past (requested date was {days_diff} days ago)."}, status=400)
        except Exception as date_val_err:
            print("Date policy validation notice:", date_val_err)

        # Validate available leave balance per year (blocks applying above available balance)
        req_ltype_raw = str(request.data.get('leave_type') or '').upper().strip()
        bal_type_key = None
        if 'COL' in req_ltype_raw or 'COMP' in req_ltype_raw or 'LOP' in req_ltype_raw or 'UNPAID' in req_ltype_raw:
            bal_type_key = None
        elif 'NH' in req_ltype_raw or 'HOLIDAY' in req_ltype_raw or 'PH' in req_ltype_raw:
            bal_type_key = 'PH'
        elif 'SL' in req_ltype_raw or 'SICK' in req_ltype_raw or 'CL' in req_ltype_raw or 'CASUAL' in req_ltype_raw:
            bal_type_key = 'SL'
        elif 'EL' in req_ltype_raw or 'EARNED' in req_ltype_raw:
            bal_type_key = 'EL'

        if bal_type_key and start_str:
            from datetime import datetime as _dt, date as _date
            def _to_d(val):
                if isinstance(val, _dt):
                    return val.date()
                if isinstance(val, _date):
                    return val
                return _dt.strptime(str(val)[:10], '%Y-%m-%d').date()

            try:
                s_d = _to_d(start_str)
                e_d = _to_d(end_str) if end_str else s_d
            except Exception:
                return Response({"error": "Invalid start_date or end_date format."}, status=400)

            if e_d < s_d:
                return Response({"error": "End date cannot be before start date."}, status=400)

            req_days_by_year = _split_leave_days_by_year(s_d, e_d)
            if req_days_by_year:
                from employees.views.common.utils import get_mongo_client
                emp_id_str = str(employee_id).strip()
                bal_client = get_mongo_client()
                if bal_client:
                    global_db = bal_client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                    bal_coll = global_db['employees_leave_balance']

                    pending_statuses = [
                        'Pending', 'Pending Handover', 'Pending Incharge',
                        'Pending HOD', 'Pending AVP', 'Pending Admin'
                    ]
                    existing_pending = list(LeaveRequest.objects.filter(
                        employee_id=emp_id_str,
                        status__in=pending_statuses,
                    ))

                    for yr, req_yr_days in req_days_by_year.items():
                        bal_doc = bal_coll.find_one({'employee_id': emp_id_str, 'as_of_year': yr})
                        if not bal_doc:
                            bal_doc = provision_employee_leave_balance(emp_id_str, client=bal_client, target_year=yr)
                        lb = (bal_doc or {}).get('leave_balances', {})
                        if bal_type_key == 'PH':
                            avail = float(lb.get('PH', lb.get('ph', lb.get('NH', lb.get('nh', 0.0)))))
                        else:
                            avail = float(lb.get(bal_type_key, lb.get(bal_type_key.lower(), 0.0)))

                        pending_yr_days = 0.0
                        for pr in existing_pending:
                            plt = str(pr.leave_type or '').upper().strip()
                            if 'COL' in plt or 'COMP' in plt or 'LOP' in plt or 'UNPAID' in plt:
                                continue
                            pkey = 'PH' if ('NH' in plt or 'HOLIDAY' in plt or 'PH' in plt) else (
                                'SL' if ('SL' in plt or 'SICK' in plt or 'CL' in plt or 'CASUAL' in plt) else (
                                    'EL' if ('EL' in plt or 'EARNED' in plt) else None
                                )
                            )
                            if pkey == bal_type_key:
                                pending_yr_days += _split_leave_days_by_year(pr.start_date, pr.end_date).get(yr, 0.0)

                        effective_avail = max(0.0, round(avail - pending_yr_days, 2))
                        if req_yr_days > effective_avail:
                            pending_note = f" (including {pending_yr_days:g} pending)" if pending_yr_days > 0 else ""
                            return Response({
                                "error": f"Insufficient {bal_type_key} balance for {yr}. Available: {effective_avail:g} day(s){pending_note}, Requested: {req_yr_days:g} day(s)."
                            }, status=400)

        leave_obj = LeaveRequest.objects.create(
            employee_id=employee_id,
            employee_name=emp_name,
            department=dept_name,
            department_id=raw_dept_id or raw_dept or dept_name,
            start_date=start_str,
            end_date=end_str,
            leave_type=request.data.get('leave_type'),
            reason=request.data.get('reason'),
            status=initial_status,
            handover_emp_id=handover_emp_id or None,
            handover_emp_name=handover_emp_name or None,
            handover_action=handover_action,
        )

        # Notify assigned handover colleague if applicable
        if handover_emp_id:
            try:
                from employees.views.mobile_app.notifications import get_notifications_collection, send_expo_push_notification
                col = get_notifications_collection()
                now_dt = datetime.now()
                ho_title = "Leave Handover Request 🤝"
                ho_msg = f"{emp_name or employee_id} ({dept_name}) assigned you for leave handover ({start_str} to {end_str}). Please accept or decline."
                col.insert_one({
                    "employee_id": str(handover_emp_id),
                    "title": ho_title,
                    "message": ho_msg,
                    "category": "leave_handover",
                    "is_read": False,
                    "action_url": "",
                    "created_at": now_dt.strftime('%Y-%m-%d %H:%M:%S'),
                    "created_at_ts": now_dt.timestamp()
                })
                send_expo_push_notification(handover_emp_id, ho_title, ho_msg, {"category": "leave_handover", "leave_id": leave_obj.id})
            except Exception as notif_e:
                print("Handover notification warning:", notif_e)
        else:
            try:
                from employees.views.mobile_app.notifications import notify_pending_approvers
                notify_pending_approvers(
                    initial_status,
                    raw_dept_id or raw_dept or dept_name,
                    employee_id,
                    "New Leave Request 📋",
                    f"{emp_name or employee_id} ({dept_name}) requested {request.data.get('leave_type')} ({start_str} to {end_str}).",
                    category="leave",
                    extra_data={"leave_id": leave_obj.id},
                )
            except Exception as notif_e:
                print("Approver leave notification warning:", notif_e)

        return Response({
            "message": "Leave requested successfully",
            "status": initial_status,
            "handover_emp_id": handover_emp_id or None,
            "handover_emp_name": handover_emp_name or None,
        }, status=201)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def my_leaves(request):
    try:
        employee_id = getattr(request, 'authenticated_employee_id', None) or request.GET.get('employee_id')
        if not employee_id:
            return Response({"error": "Employee ID is required"}, status=400)
            
        leaves = LeaveRequest.objects.filter(employee_id=employee_id).order_by('-applied_on')
        reg = Register.objects.filter(employee_id=str(employee_id).strip()).first()
        reg_map = {str(employee_id).strip(): reg.department} if reg and reg.department else {}
        prof_dept_map = _get_profile_dept_map([employee_id])

        data = [_serialize_leave_item(l, resolve_leave_department(l, reg_map, prof_dept_map=prof_dept_map)) for l in leaves]
        return Response(data, status=200)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def pending_leaves(request):
    try:
        from django.db.models import Q
        from employees.views.common.utils import get_request_user_approval_context, resolve_department_filter

        department_id = request.GET.get('department_id')
        department = request.GET.get('department')
        status_filter = request.GET.get('status')
        
        leaves = list(LeaveRequest.objects.all().order_by('-applied_on'))

        ctx = get_request_user_approval_context(request)
        is_avp = ctx['is_avp']
        is_hod = ctx['is_hod']
        is_incharge = ctx['is_incharge']
        is_admin = ctx['is_admin']
        caller_id = ctx['employee_id']
        assigned_depts = ctx['assigned_departments']

        if is_avp:
            # 1. AVP Level: View HOD leaves and leaves from departments without HOD (Pending AVP / Pending)
            if status_filter and status_filter != 'All':
                leaves = [l for l in leaves if (l.status or '').lower() == status_filter.lower()]
            elif status_filter == 'All':
                leaves = [l for l in leaves if (l.status or '') != 'Pending Handover']
            else:
                leaves = [l for l in leaves if (l.status or '').lower() in ['pending avp', 'pending']]
            target_depts = [department] if department and department != 'All' else (assigned_depts or [])
            if target_depts:
                dept_ctx = resolve_department_filter(",".join(target_depts))
                is_dept_match = dept_ctx['is_match']
                matching_emp_ids = dept_ctx['matching_employee_ids'] or set()
                leaves = [
                    l for l in leaves
                    if (matching_emp_ids and str(l.employee_id).strip() in matching_emp_ids)
                    or is_dept_match(l.department)
                    or is_dept_match(l.department_id)
                ]

        elif is_hod:
            # 2. HOD Level: View department leaves waiting for HOD approval
            if caller_id:
                leaves = [l for l in leaves if str(l.employee_id).strip() != str(caller_id).strip()]

            if status_filter and status_filter != 'All':
                leaves = [l for l in leaves if (l.status or '').lower() == status_filter.lower()]
            elif status_filter == 'All':
                leaves = [l for l in leaves if (l.status or '') != 'Pending Handover']
            else:
                leaves = [l for l in leaves if (l.status or '').lower() in ['pending hod', 'pending']]

            target_depts = assigned_depts or ([department] if department and department != 'All' else [])
            if target_depts:
                dept_ctx = resolve_department_filter(",".join(target_depts))
                is_dept_match = dept_ctx['is_match']
                matching_emp_ids = dept_ctx['matching_employee_ids'] or set()
                filtered = []
                for l in leaves:
                    if matching_emp_ids and str(l.employee_id).strip() in matching_emp_ids:
                        filtered.append(l)
                    elif is_dept_match(l.department) or is_dept_match(l.department_id):
                        filtered.append(l)
                leaves = filtered
            else:
                leaves = []

        elif is_incharge:
            # 3. INCHARGE Level: View ward/department staff leaves for Level 1 review
            if caller_id:
                leaves = [l for l in leaves if str(l.employee_id).strip() != str(caller_id).strip()]

            if status_filter and status_filter != 'All':
                if status_filter.lower() == 'approved':
                    leaves = [l for l in leaves if (l.status or '').lower() == 'approved' or str(getattr(l, 'incharge_id', '')).strip() == str(caller_id).strip() or (l.status or '') == 'Pending HOD']
                else:
                    leaves = [l for l in leaves if (l.status or '').lower() == status_filter.lower()]
            elif status_filter == 'All':
                leaves = [l for l in leaves if (l.status or '') != 'Pending Handover']
            else:
                leaves = [l for l in leaves if (l.status or '').lower() in ['pending incharge', 'pending']]

            target_depts = assigned_depts or ([department] if department and department != 'All' else [])
            if target_depts:
                dept_ctx = resolve_department_filter(",".join(target_depts))
                is_dept_match = dept_ctx['is_match']
                matching_emp_ids = dept_ctx['matching_employee_ids'] or set()
                filtered = []
                for l in leaves:
                    if matching_emp_ids and str(l.employee_id).strip() in matching_emp_ids:
                        filtered.append(l)
                    elif is_dept_match(l.department) or is_dept_match(l.department_id):
                        filtered.append(l)
                leaves = filtered
            else:
                leaves = []

        elif is_admin:
            # 4. ADMIN: Full visibility (with AVP tagging for optional filtering)
            if status_filter and status_filter != 'All':
                leaves = [l for l in leaves if (l.status or '').lower() == status_filter.lower()]
            elif status_filter == 'All':
                leaves = [l for l in leaves if (l.status or '') != 'Pending Handover']
            elif not status_filter:
                leaves = [l for l in leaves if (l.status or '') in ['Pending', 'Pending Admin', 'Pending Incharge', 'Pending HOD', 'Pending AVP']]
            if department and department != 'All':
                dept_ctx = resolve_department_filter(department)
                target_terms = dept_ctx['target_terms']
                leaves = [l for l in leaves if any(t.lower() in (l.department or '').lower() or t.lower() in (l.department_id or '').lower() for t in target_terms)]
        else:
            # Non-approver employee has no approval items
            return Response([], status=200)

        emp_ids = [str(l.employee_id).strip() for l in leaves if l.employee_id]
        reg_map = {
            str(r.employee_id).strip(): (r.department or '')
            for r in Register.objects.filter(employee_id__in=emp_ids)
        }

        from employees.views.common.utils import get_cached_reference_maps
        dept_map, _, _ = get_cached_reference_maps()

        missing_name_eids = [str(l.employee_id).strip() for l in leaves if l.employee_id and not l.employee_name]
        prof_map = {}
        if missing_name_eids:
            try:
                from employees.views.common.utils import get_mongo_client
                client = get_mongo_client()
                if client:
                    global_db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                    profs = list(global_db['backend_diagnostics_profile'].find(
                        {'employeeId': {'$in': missing_name_eids}},
                        {'employeeId': 1, 'employeeName': 1, 'name': 1}
                    ))
                    for p in profs:
                        eid = str(p.get('employeeId', '')).strip()
                        pname = p.get('employeeName') or p.get('name')
                        if eid and pname:
                            prof_map[eid] = pname
            except Exception:
                pass

        avp_emp_ids = set()
        try:
            for reg in Register.objects.all():
                r_role = str(getattr(reg, 'role', '') or '').upper()
                if 'AVP' in r_role and getattr(reg, 'employee_id', None):
                    avp_emp_ids.add(str(reg.employee_id).strip())
        except Exception:
            pass
        try:
            from employees.views.common.utils import get_mongo_client
            client = get_mongo_client()
            if client:
                global_db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                avp_profs = list(global_db['backend_diagnostics_profile'].find(
                    {
                        '$or': [
                            {'primaryRole': {'$in': ['HR-R-AVP', 'AVP']}},
                            {'roles': {'$in': ['HR-R-AVP', 'AVP']}},
                            {'additionalRoles': {'$in': ['HR-R-AVP', 'AVP']}},
                            {'entitlements': {'$in': ['HR-R-AVP', 'AVP']}},
                            {'role': {'$in': ['HR-R-AVP', 'AVP']}},
                        ]
                    },
                    {'employeeId': 1}
                ))
                for p in avp_profs:
                    if p.get('employeeId'):
                        avp_emp_ids.add(str(p.get('employeeId')).strip())
        except Exception:
            pass

        prof_dept_map = _get_profile_dept_map(emp_ids)
        data = []
        for l in leaves:
            item = _serialize_leave_item(l, resolve_leave_department(l, reg_map, dept_map, prof_dept_map), prof_map)
            item['is_avp_request'] = (
                str(l.employee_id).strip() in avp_emp_ids
                or (l.status or '') == 'Pending Admin'
            )
            item['is_admin_direct'] = ((l.status or '') == 'Pending Admin')
            data.append(item)
        return Response(data, status=200)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def leave_history(request):
    try:
        status_filter = request.GET.get('status')
        employee_name = request.GET.get('employee_name')
        department = request.GET.get('department')
        from_date = request.GET.get('from_date')
        to_date = request.GET.get('to_date')
        
        leaves = LeaveRequest.objects.all()
        
        if status_filter and status_filter != 'All':
            leaves = leaves.filter(status=status_filter)
        if employee_name:
            leaves = leaves.filter(employee_name__icontains=employee_name)
        from django.db.models import Q
        from employees.views.common.utils import get_request_user_hod_departments, resolve_department_filter

        is_supervisor, supervisor_assigned_depts = get_request_user_hod_departments(request)

        if is_supervisor:
            if supervisor_assigned_depts:
                target_depts = [department] if (department and department != 'All') else supervisor_assigned_depts
                target_terms = set()
                matching_emp_ids = set()
                for d in target_depts:
                    d_ctx = resolve_department_filter(d)
                    target_terms.update(d_ctx.get('target_terms', []))
                    matching_emp_ids.update(d_ctx.get('matching_employee_ids') or set())
                
                q_dept = Q()
                if matching_emp_ids:
                    q_dept |= Q(employee_id__in=matching_emp_ids)
                for t in target_terms:
                    q_dept |= Q(department__icontains=t) | Q(department_id__icontains=t)
                leaves = leaves.filter(q_dept)
            else:
                leaves = leaves.none()
        elif department and department != 'All':
            dept_ctx = resolve_department_filter(department)
            target_terms = dept_ctx['target_terms']
            matching_emp_ids = dept_ctx['matching_employee_ids'] or set()
            
            q_dept = Q()
            if matching_emp_ids:
                q_dept |= Q(employee_id__in=matching_emp_ids)
            for t in target_terms:
                q_dept |= Q(department__icontains=t) | Q(department_id__icontains=t)
            leaves = leaves.filter(q_dept)
        if from_date:
            leaves = leaves.filter(end_date__gte=from_date)
        if to_date:
            leaves = leaves.filter(start_date__lte=to_date)
            
        leaves = leaves.order_by('-applied_on')
        
        hist_emp_ids = [str(l.employee_id).strip() for l in leaves if l.employee_id]
        hist_reg_map = {
            str(r.employee_id).strip(): (r.department or '')
            for r in Register.objects.filter(employee_id__in=hist_emp_ids)
        }
        from employees.views.common.utils import get_cached_reference_maps
        dept_map, _, _ = get_cached_reference_maps()

        hist_prof_map = {}
        hist_prof_dept_map = {}
        if hist_emp_ids:
            try:
                from employees.views.common.utils import get_mongo_client
                client = get_mongo_client()
                if client:
                    global_db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                    profs = list(global_db['backend_diagnostics_profile'].find(
                        {'employeeId': {'$in': hist_emp_ids}},
                        {'employeeId': 1, 'employeeName': 1, 'name': 1, 'department': 1}
                    ))
                    for p in profs:
                        eid = str(p.get('employeeId', '')).strip()
                        pname = p.get('employeeName') or p.get('name')
                        pdept = str(p.get('department') or '').strip()
                        if eid and pname:
                            hist_prof_map[eid] = pname
                        if eid and pdept:
                            hist_prof_dept_map[eid] = pdept
            except Exception:
                pass

        data = [_serialize_leave_item(l, resolve_leave_department(l, hist_reg_map, dept_map, hist_prof_dept_map), hist_prof_map) for l in leaves]
        return Response(data, status=200)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)


@api_view(['PUT', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def update_leave_status(request, leave_id):
    try:
        from employees.views.common.utils import get_request_user_approval_context
        from django.utils import timezone

        status_val = request.data.get('status')
        reviewer_name = request.data.get('reviewer_name') or 'Reviewer'
        remarks = request.data.get('remarks') or request.data.get('admin_remarks') or ''
        reviewer_role = str(request.data.get('reviewer_role') or '').strip().upper()

        if status_val not in ['Approved', 'Rejected']:
            return Response({"error": "Invalid status. Must be 'Approved' or 'Rejected'"}, status=400)

        leave = LeaveRequest.objects.get(id=leave_id)
        prev_status = leave.status
        now_dt = timezone.now()

        ctx = get_request_user_approval_context(request)
        caller_id = str(ctx.get('employee_id') or '').strip()
        if caller_id and caller_id == str(leave.employee_id).strip():
            return Response({"error": "You cannot approve or reject your own leave request."}, status=403)

        is_incharge = ctx['is_incharge'] or (reviewer_role in {'HR-R-INC', 'INCHARGE', 'INC'})
        is_hod = (ctx['is_hod'] or (reviewer_role in {'HR-R-HOD', 'HOD'})) and not ctx['is_avp']
        is_avp = ctx['is_avp'] or (reviewer_role in {'HR-R-AVP', 'AVP'})
        is_admin = ctx['is_admin'] or (reviewer_role in {'SD-R-HR', 'HR-ADMIN', 'ADMIN'})

        final_approved = False
        action_msg = ""

        if is_incharge and not (is_hod or is_avp or is_admin):
            # Incharge (Level 1 Review):
            leave.incharge_id = ctx['employee_id'] or ''
            leave.incharge_name = reviewer_name
            leave.incharge_action = status_val
            leave.incharge_remarks = remarks
            leave.incharge_date = now_dt
            if status_val == 'Approved':
                from employees.views.common.utils import get_department_hr_approvers
                req_dept = getattr(leave, 'department_id', '') or getattr(leave, 'department', '')
                approvers = get_department_hr_approvers(req_dept) if req_dept else {'has_hod': False, 'has_avp': False}

                if approvers.get('has_hod'):
                    leave.status = 'Pending HOD'
                    action_msg = f"Leave recommended by Incharge {reviewer_name} and forwarded to HOD."
                elif approvers.get('has_avp'):
                    leave.status = 'Pending AVP'
                    action_msg = f"Leave recommended by Incharge {reviewer_name} and forwarded to AVP."
                else:
                    leave.status = 'Pending Admin'
                    action_msg = f"Leave recommended by Incharge {reviewer_name} and forwarded to Admin."
            else:
                leave.status = 'Rejected'
                action_msg = f"Leave rejected by Incharge {reviewer_name}."

        elif is_hod and not is_avp:
            # HOD (Level 2 or Direct Approver):
            leave.hod_id = ctx['employee_id'] or ''
            leave.hod_name = reviewer_name
            leave.hod_action = status_val
            leave.hod_remarks = remarks
            leave.hod_date = now_dt
            if status_val == 'Approved':
                leave.status = 'Approved'
                final_approved = True
                action_msg = f"Leave approved by HOD {reviewer_name}."
            else:
                leave.status = 'Rejected'
                action_msg = f"Leave rejected by HOD {reviewer_name}."

        elif is_avp:
            # AVP (Top Management Approver for HOD leaves):
            leave.avp_id = ctx['employee_id'] or ''
            leave.avp_name = reviewer_name
            leave.avp_action = status_val
            leave.avp_remarks = remarks
            leave.avp_date = now_dt
            if status_val == 'Approved':
                leave.status = 'Approved'
                final_approved = True
                action_msg = f"HOD leave approved by AVP {reviewer_name}."
            else:
                leave.status = 'Rejected'
                action_msg = f"HOD leave rejected by AVP {reviewer_name}."

        else:
            # Admin or generic fallback
            leave.status = status_val
            if status_val == 'Approved':
                final_approved = True
            action_msg = f"Leave {status_val.lower()} by {reviewer_name}."

        leave.reviewed_by_name = reviewer_name
        leave.save()
        
        # Update roster ONLY if final approved
        if final_approved:
            try:
                start_date_obj = leave.start_date
                end_date_obj = leave.end_date
                
                leave_shift = Shift.objects.filter(name__iexact=leave.leave_type).first()
                if not leave_shift:
                    lt_upper = str(leave.leave_type or '').upper()
                    if 'SICK' in lt_upper or 'SL' in lt_upper:
                        leave_shift = Shift.objects.filter(name='SL').first()
                    elif 'EARN' in lt_upper or 'EL' in lt_upper:
                        leave_shift = Shift.objects.filter(name='EL').first()
                    elif 'HOLIDAY' in lt_upper or 'PH' in lt_upper or 'NH' in lt_upper:
                        leave_shift = Shift.objects.filter(name='PH').first()
                    elif 'COMP' in lt_upper or 'COL' in lt_upper:
                        leave_shift = Shift.objects.filter(name='COL').first()

                employee_obj = Employee.objects.filter(employee_id=leave.employee_id).first()
                if not employee_obj and leave.employee_id:
                    reg_u = Register.objects.filter(employee_id=str(leave.employee_id).strip()).first()
                    employee_obj = Employee.objects.create(
                        employee_id=str(leave.employee_id).strip(),
                        name=leave.employee_name or (reg_u.name if reg_u else f"Employee {leave.employee_id}"),
                        department=leave.department or (reg_u.department if reg_u else "General"),
                        is_active=True
                    )
                
                if leave_shift and employee_obj:
                    from employees.views.common.utils import get_mongo_client
                    roster_snapshot = {}
                    current_date = start_date_obj
                    while current_date <= end_date_obj:
                        sched = EmployeeShiftSchedule.objects.filter(employee=employee_obj, date=current_date).select_related('shift').first()
                        date_key = current_date.strftime('%Y-%m-%d')
                        if sched:
                            roster_snapshot[date_key] = sched.shift_id if sched.shift_id else None
                            sched.shift = leave_shift
                            sched.save()
                        else:
                            roster_snapshot[date_key] = None
                            last_sched = EmployeeShiftSchedule.objects.order_by('-id').first()
                            new_id = (last_sched.id + 1) if last_sched else 1
                            EmployeeShiftSchedule.objects.create(
                                id=new_id,
                                employee=employee_obj,
                                date=current_date,
                                shift=leave_shift
                            )
                        current_date += timedelta(days=1)

                    try:
                        snap_client = get_mongo_client()
                        if snap_client and roster_snapshot:
                            snap_db = snap_client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                            snap_db['hr_leave_roster_snapshots'].update_one(
                                {'leave_id': leave.id},
                                {'$set': {
                                    'leave_id': leave.id,
                                    'employee_id': str(leave.employee_id).strip(),
                                    'shifts': roster_snapshot,
                                    'saved_at': datetime.now(),
                                }},
                                upsert=True,
                            )
                    except Exception as snap_e:
                        print("Roster snapshot save warning:", snap_e)
            except Exception as roster_e:
                import traceback
                traceback.print_exc()
                print("Failed to update roster on leave approval:", roster_e)

        # Synchronize leave balance in Mongo ONLY if final approved
        try:
            if final_approved and prev_status != 'Approved':
                from pymongo import MongoClient
                mongo_uri = os.environ.get('GLOBAL_DB_HOST', 'mongodb://admin:SMRFT%40prod2026@45.252.190.162:27017/')
                client = MongoClient(mongo_uri)
                global_db = client['Global']
                bal_coll = global_db['employees_leave_balance']
                
                emp_id_str = str(leave.employee_id).strip()
                # Calculate days requested (split by year below)
                if leave.start_date and leave.end_date:
                    leave_days = (leave.end_date - leave.start_date).days + 1
                else:
                    leave_days = 1.0

                ltype_upper = str(leave.leave_type or '').upper().strip()
                type_key = None
                if 'NH' in ltype_upper or 'HOLIDAY' in ltype_upper or 'PH' in ltype_upper:
                    type_key = 'PH'
                elif 'SL' in ltype_upper or 'SICK' in ltype_upper:
                    type_key = 'SL'
                elif 'EL' in ltype_upper or 'EARNED' in ltype_upper:
                    type_key = 'EL'
                elif 'CL' in ltype_upper or 'CASUAL' in ltype_upper:
                    type_key = 'SL'
                elif 'COL' in ltype_upper or 'COMP' in ltype_upper:
                    type_key = None  # Comp-off does not deduct from annual quota

                if type_key:
                    days_by_year = _split_leave_days_by_year(leave.start_date, leave.end_date)
                    for yr, yr_days in days_by_year.items():
                        bal_doc = bal_coll.find_one({'employee_id': emp_id_str, 'as_of_year': yr})
                        if not bal_doc:
                            bal_doc = provision_employee_leave_balance(emp_id_str, client=client, target_year=yr)
                        if not bal_doc:
                            continue
                        lb = dict(bal_doc.get('leave_balances', {}))
                        if type_key == 'PH':
                            current_val = float(lb.get('PH', lb.get('ph', lb.get('NH', lb.get('nh', 0.0)))))
                            lb.pop('NH', None)
                        else:
                            current_val = float(lb.get(type_key, lb.get(type_key.lower(), 0.0)))
                        new_val = max(0.0, round(current_val - yr_days, 2))
                        lb[type_key] = new_val
                        el_v = float(lb.get('EL', 0.0))
                        ph_v = float(lb.get('PH', lb.get('NH', 0.0)))
                        sl_v = float(lb.get('SL', 0.0))
                        lb['total_available'] = round(el_v + ph_v + sl_v, 2)
                        bal_coll.update_one({'_id': bal_doc['_id']}, {'$set': {'leave_balances': lb, 'updated_at': datetime.now()}})
        except Exception as bal_err:
            print("Error updating leave balance in Mongo:", bal_err)

        # Auto-create real-time notification + push for the employee (and HOD if Incharge recommended)
        try:
            from employees.views.mobile_app.notifications import get_notifications_collection, send_expo_push_notification, notify_pending_approvers
            col = get_notifications_collection()
            now_dt = datetime.now()
            start_str = leave.start_date.strftime('%d %b %Y') if hasattr(leave.start_date, 'strftime') else str(leave.start_date)
            end_str = leave.end_date.strftime('%d %b %Y') if hasattr(leave.end_date, 'strftime') else str(leave.end_date)
            remark_note = f" Remarks: {remarks}" if remarks else ""

            if is_incharge and status_val == 'Approved':
                title = "Leave Recommended by Incharge ⏱️"
                message = f"Your request for {leave.leave_type} ({start_str} to {end_str}) was recommended by Incharge {reviewer_name} and forwarded to HOD."
            elif final_approved:
                title = "Leave Approved ✅"
                message = f"Your request for {leave.leave_type} ({start_str} to {end_str}) has been approved by {reviewer_name}."
            else:
                title = "Leave Rejected ❌"
                message = f"Your request for {leave.leave_type} ({start_str} to {end_str}) has been rejected by {reviewer_name}.{remark_note}"

            col.insert_one({
                "employee_id": str(leave.employee_id),
                "title": title,
                "message": message,
                "category": "leave",
                "is_read": False,
                "action_url": "",
                "created_at": now_dt.strftime('%Y-%m-%d %H:%M:%S'),
                "created_at_ts": now_dt.timestamp()
            })
            send_expo_push_notification(
                leave.employee_id,
                title,
                message,
                {"category": "leave", "leave_id": leave.id},
            )
            if is_incharge and status_val == 'Approved':
                dept_key = getattr(leave, 'department_id', '') or getattr(leave, 'department', '')
                notify_pending_approvers(
                    'Pending HOD',
                    dept_key,
                    leave.employee_id,
                    "Leave Forwarded to HOD 📋",
                    f"{getattr(leave, 'employee_name', None) or leave.employee_id}'s {leave.leave_type} ({start_str} to {end_str}) was recommended by Incharge {reviewer_name}.",
                    category="leave",
                    extra_data={"leave_id": leave.id},
                )
        except Exception as notif_err:
            print("Error pushing leave notification", notif_err)

        if final_approved:
            try:
                from employees.views.leave_management.leave_email_alerts import trigger_leave_email_alerts
                trigger_leave_email_alerts(leave, event_type='approved', approver_name=reviewer_name)
            except Exception as email_err:
                print("Leave approval email alert warning:", email_err)
            
        return Response({"message": action_msg or f"Leave {status_val}", "status": leave.status}, status=200)
    except LeaveRequest.DoesNotExist:
        return Response({"error": "Leave request not found"}, status=404)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)



@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_leave_balances(request):
    """
    Retrieve employee leave balances from employees_leave_balance collection.
    Supports query params:
      - employee_id: filter by specific employee ID
      - department: filter by department name or code (or 'All')
      - search: filter by name or ID
      - balance_filter: 'all' | 'has_balance' | 'zero_balance' | 'high_balance'
      - export: 'csv'
    """
    import os
    import csv
    import re
    from pymongo import MongoClient
    from django.http import HttpResponse

    try:
        from employees.views.common.utils import get_mongo_client
        client = get_mongo_client()
        if not client:
            mongo_uri = os.environ.get('GLOBAL_DB_HOST', 'mongodb://admin:SMRFT%40prod2026@45.252.190.162:27017/')
            client = MongoClient(mongo_uri)
        db = client['Global']
        coll = db['employees_leave_balance']

        emp_id = request.query_params.get('employee_id')
        dept_param = request.query_params.get('department')
        search_query = request.query_params.get('search', '').strip()
        balance_filter = request.query_params.get('balance_filter', 'all')
        export_csv = request.query_params.get('export') == 'csv'
        try:
            target_year = int(request.query_params.get('year') or _get_leave_year_for_date())
        except (TypeError, ValueError):
            target_year = _get_leave_year_for_date()

        from employees.views.common.utils import get_request_user_hod_departments
        is_hod, hod_assigned_depts = get_request_user_hod_departments(request)

        # Build mongo query
        query = {'as_of_year': target_year}
        if emp_id:
            query['employee_id'] = str(emp_id).strip()

        if is_hod:
            if hod_assigned_depts:
                if dept_param and dept_param.lower() != 'all':
                    dept_escaped = re.escape(dept_param.strip())
                    query['$or'] = [
                        {'department': {'$regex': f'^{dept_escaped}$', '$options': 'i'}},
                        {'department_code': {'$regex': f'^{dept_escaped}$', '$options': 'i'}},
                        {'raw_department': {'$regex': f'^{dept_escaped}$', '$options': 'i'}}
                    ]
                else:
                    dept_or_conds = []
                    for ad in hod_assigned_depts:
                        ad_escaped = re.escape(ad.strip())
                        dept_or_conds.extend([
                            {'department': {'$regex': f'^{ad_escaped}$', '$options': 'i'}},
                            {'department_code': {'$regex': f'^{ad_escaped}$', '$options': 'i'}},
                            {'raw_department': {'$regex': f'^{ad_escaped}$', '$options': 'i'}}
                        ])
                    query['$or'] = dept_or_conds
            else:
                query['employee_id'] = '__NONE__'
        elif dept_param and dept_param.lower() != 'all':
            dept_escaped = re.escape(dept_param.strip())
            query['$or'] = [
                {'department': {'$regex': f'^{dept_escaped}$', '$options': 'i'}},
                {'department_code': {'$regex': f'^{dept_escaped}$', '$options': 'i'}},
                {'raw_department': {'$regex': f'^{dept_escaped}$', '$options': 'i'}}
            ]

        if search_query:
            search_escaped = re.escape(search_query)
            search_cond = [
                {'employee_id': {'$regex': search_escaped, '$options': 'i'}},
                {'employee_name': {'$regex': search_escaped, '$options': 'i'}},
                {'designation': {'$regex': search_escaped, '$options': 'i'}}
            ]
            if '$or' in query:
                query['$and'] = [
                    {'$or': query.pop('$or')},
                    {'$or': search_cond}
                ]
            else:
                query['$or'] = search_cond

        if balance_filter == 'has_balance':
            query['leave_balances.total_available'] = {'$gt': 0}
        elif balance_filter == 'zero_balance':
            query['leave_balances.total_available'] = {'$lte': 0}
        elif balance_filter == 'high_balance':
            query['leave_balances.total_available'] = {'$gte': 10}

        include_inactive = str(request.query_params.get('include_inactive', 'false')).lower() in ['true', '1', 'yes']
        from employees.views.common.utils import get_inactive_employee_ids
        inactive_ids = get_inactive_employee_ids()
        if not include_inactive and inactive_ids and 'employee_id' in query:
            if isinstance(query['employee_id'], str) and query['employee_id'] in inactive_ids:
                return Response({'summary': {'total_employees': 0, 'total_available_leaves': 0, 'total_el': 0, 'total_nh': 0, 'total_sl': 0, 'filtered_count': 0, 'departments': []}, 'records': []}, status=200)

        # Fetch records directly and filter/sort in memory (fast and avoids DB timeout)
        raw_records = list(coll.find(query))
        if not include_inactive and inactive_ids:
            raw_records = [r for r in raw_records if str(r.get('employee_id')).strip() not in inactive_ids]
        raw_records.sort(key=lambda r: (-float(r.get('leave_balances', {}).get('total_available', 0.0)), str(r.get('employee_id', ''))))

        # Fallback: If querying a specific employee and no balance record exists yet for target_year, provision it
        if not raw_records and emp_id:
            try:
                prov = provision_employee_leave_balance(emp_id, client=client, target_year=target_year)
                if prov:
                    raw_records = [prov]
            except Exception as fb_err:
                print("Error in fallback leave balance creation:", fb_err)

        # Format records and calculate approved leave taken strictly within target_year
        records = []
        rec_emp_ids = [str(r.get('employee_id')).strip() for r in raw_records if r.get('employee_id')]
        taken_summary = {}
        if rec_emp_ids:
            try:
                # Excel baseline is accurate up to 2026-11-25; only count Approved leaves within target_year cycle (Dec 26 .. Dec 25)
                yr_start, yr_end = _get_leave_year_bounds(target_year)

                approved_reqs = LeaveRequest.objects.filter(employee_id__in=rec_emp_ids, status='Approved')
                for req in approved_reqs:
                    s_date = req.start_date.date() if hasattr(req.start_date, 'date') else req.start_date
                    e_date = req.end_date.date() if hasattr(req.end_date, 'date') else req.end_date
                    if not e_date or e_date < yr_start or (s_date and s_date > yr_end):
                        continue
                    eff_start = max(s_date, yr_start) if s_date else yr_start
                    eff_end = min(e_date, yr_end)
                    if eff_end < eff_start:
                        continue
                    days = (eff_end - eff_start).days + 1
                    eid = str(req.employee_id).strip()
                    ltype = str(req.leave_type or '').upper().strip()
                    if 'COL' in ltype or 'COMP' in ltype:
                        continue

                    tkey = 'EL'
                    if 'NH' in ltype or 'HOLIDAY' in ltype or 'PH' in ltype:
                        tkey = 'PH'
                    elif 'SL' in ltype or 'SICK' in ltype or 'CL' in ltype or 'CASUAL' in ltype:
                        tkey = 'SL'

                    if eid not in taken_summary:
                        taken_summary[eid] = {'total_taken': 0.0, 'EL': 0.0, 'PH': 0.0, 'SL': 0.0}
                    taken_summary[eid]['total_taken'] += days
                    taken_summary[eid][tkey] = taken_summary[eid].get(tkey, 0.0) + days
            except Exception as t_err:
                print("Error computing taken leaves summary:", t_err)

        for doc in raw_records:
            doc['_id'] = str(doc['_id'])
            if 'created_at' in doc and hasattr(doc['created_at'], 'isoformat'):
                doc['created_at'] = doc['created_at'].isoformat()
            if 'updated_at' in doc and hasattr(doc['updated_at'], 'isoformat'):
                doc['updated_at'] = doc['updated_at'].isoformat()
            
            eid = str(doc.get('employee_id')).strip()
            ee = doc.get('eligible_entitlement', {})
            lb = doc.get('leave_balances', {})

            el_elig = float(ee.get('EL', ee.get('el', 12.0)))
            nh_elig = float(ee.get('PH', ee.get('ph', ee.get('NH', ee.get('nh', 9.0)))))
            sl_elig = float(ee.get('SL', ee.get('sl', 12.0)))
            tot_elig = float(ee.get('total_eligible', el_elig + nh_elig + sl_elig))

            # Determine taken leaves from sheet (prioritizing explicit leaves_taken document)
            lt_doc = doc.get('leaves_taken', {})
            if lt_doc and ('EL' in lt_doc or 'total_taken' in lt_doc):
                el_sheet_taken = float(lt_doc.get('EL', 0.0))
                nh_sheet_taken = float(lt_doc.get('PH', lt_doc.get('ph', lt_doc.get('NH', 0.0))))
                sl_sheet_taken = float(lt_doc.get('SL', 0.0))
            else:
                el_sheet_taken = float(lb.get('EL', lb.get('el', 0.0)))
                nh_sheet_taken = float(lb.get('PH', lb.get('ph', lb.get('NH', lb.get('nh', 0.0)))))
                sl_sheet_taken = float(lb.get('SL', lb.get('sl', 0.0)))

            req_taken = taken_summary.get(eid, {'total_taken': 0.0, 'EL': 0.0, 'PH': 0.0, 'SL': 0.0})

            el_taken_tot = round(el_sheet_taken + req_taken.get('EL', 0.0), 2)
            nh_taken_tot = round(nh_sheet_taken + req_taken.get('PH', req_taken.get('NH', 0.0)), 2)
            sl_taken_tot = round(sl_sheet_taken + req_taken.get('SL', 0.0), 2)
            total_taken_tot = round(el_taken_tot + nh_taken_tot + sl_taken_tot, 2)

            doc['leaves_taken'] = {
                'total_taken': total_taken_tot,
                'EL': el_taken_tot,
                'PH': nh_taken_tot,
                'SL': sl_taken_tot
            }

            el_rem = max(0.0, round(el_elig - el_taken_tot, 2))
            nh_rem = max(0.0, round(nh_elig - nh_taken_tot, 2))
            sl_rem = max(0.0, round(sl_elig - sl_taken_tot, 2))
            tot_rem = round(el_rem + nh_rem + sl_rem, 2)

            doc['leave_balances'] = {
                'EL': el_rem,
                'PH': nh_rem,
                'SL': sl_rem,
                'total_available': tot_rem
            }
            doc['eligible_entitlement'] = {
                'EL': el_elig,
                'PH': nh_elig,
                'SL': sl_elig,
                'total_eligible': tot_elig
            }
            records.append(doc)

        # Handle CSV export
        if export_csv:
            response = HttpResponse(content_type='text/csv; charset=utf-8')
            response['Content-Disposition'] = f'attachment; filename="Employee_Leave_Balances_{datetime.now().strftime("%Y%m%d")}.csv"'
            writer = csv.writer(response)
            writer.writerow([
                'S.No', 'Employee ID', 'Employee Name', 'Department', 'Department Code',
                'Designation', 'DOJ', 'Total Allocated Leaves', 'Total Leaves Used', 'Total Remaining Balance',
                'EL Remaining', 'EL Used', 'EL Total',
                'PH Remaining', 'PH Used', 'PH Total',
                'SL Remaining', 'SL Used', 'SL Total'
            ])
            for idx, r in enumerate(records, 1):
                lb = r.get('leave_balances', {})
                ee = r.get('eligible_entitlement', {})
                lt = r.get('leaves_taken', {})
                writer.writerow([
                    idx,
                    r.get('employee_id', ''),
                    r.get('employee_name', ''),
                    r.get('department', ''),
                    r.get('department_code', ''),
                    r.get('designation', ''),
                    r.get('doj', ''),
                    ee.get('total_eligible', 33),
                    lt.get('total_taken', 0),
                    lb.get('total_available', 0),
                    lb.get('EL', 0),
                    lt.get('EL', 0),
                    ee.get('EL', 12),
                    lb.get('PH', lb.get('NH', 0)),
                    lt.get('PH', lt.get('NH', 0)),
                    ee.get('PH', ee.get('NH', 9)),
                    lb.get('SL', 0),
                    lt.get('SL', 0),
                    ee.get('SL', 12)
                ])
            return response

        # Aggregate summary statistics across active documents in collection for target_year
        pipeline = [{'$match': {'as_of_year': target_year}}]
        if not include_inactive and inactive_ids:
            pipeline.append({'$match': {'employee_id': {'$nin': list(inactive_ids)}}})
        if is_hod:
            if hod_assigned_depts:
                hod_match_conds = []
                for ad in hod_assigned_depts:
                    ad_escaped = re.escape(ad.strip())
                    hod_match_conds.extend([
                        {'department': {'$regex': f'^{ad_escaped}$', '$options': 'i'}},
                        {'department_code': {'$regex': f'^{ad_escaped}$', '$options': 'i'}},
                        {'raw_department': {'$regex': f'^{ad_escaped}$', '$options': 'i'}}
                    ])
                pipeline.append({'$match': {'$or': hod_match_conds}})
            else:
                pipeline.append({'$match': {'employee_id': '__NONE__'}})

        pipeline.extend([
            {'$group': {
                '_id': '$department',
                'department_code': {'$first': '$department_code'},
                'count': {'$sum': 1},
                'total_leaves': {'$sum': '$leave_balances.total_available'},
                'total_el': {'$sum': '$leave_balances.EL'},
                'total_nh': {'$sum': {'$ifNull': ['$leave_balances.PH', '$leave_balances.NH']}},
                'total_sl': {'$sum': '$leave_balances.SL'},
                'total_eligible': {'$sum': '$eligible_entitlement.total_eligible'},
                'total_taken': {'$sum': '$leaves_taken.total_taken'}
            }},
            {'$sort': {'total_leaves': -1}}
        ])
        dept_summary_raw = []
        if not emp_id:
            try:
                dept_summary_raw = list(coll.aggregate(pipeline, maxTimeMS=4000))
            except Exception as agg_err:
                print("Aggregate warning, fallback to records summary:", agg_err)

        dept_summary = []
        overall_total_leaves = 0.0
        overall_total_el = 0.0
        overall_total_nh = 0.0
        overall_total_sl = 0.0
        overall_total_eligible = 0.0
        overall_total_taken = 0.0
        overall_total_emps = 0

        if dept_summary_raw:
            for d in dept_summary_raw:
                d_dept = d['_id'] or 'Uncategorized'
                c = d['count']
                tot = round(d.get('total_leaves', 0.0), 2)
                el = round(d.get('total_el', 0.0), 2)
                nh = round(d.get('total_nh', 0.0), 2)
                sl = round(d.get('total_sl', 0.0), 2)
                elig = round(d.get('total_eligible', 0.0), 2)
                taken = round(d.get('total_taken', 0.0), 2)

                dept_summary.append({
                    'department': d_dept,
                    'department_code': d.get('department_code', ''),
                    'employee_count': c,
                    'total_leaves': tot,
                    'total_el': el,
                    'total_nh': nh,
                    'total_sl': sl,
                    'total_eligible': elig,
                    'total_taken': taken,
                    'avg_leaves_per_emp': round(tot / c, 1) if c else 0.0
                })

                overall_total_leaves += tot
                overall_total_el += el
                overall_total_nh += nh
                overall_total_sl += sl
                overall_total_eligible += elig
                overall_total_taken += taken
                overall_total_emps += c
        else:
            for r in records:
                lb = r.get('leave_balances', {})
                ee = r.get('eligible_entitlement', {})
                lt = r.get('leaves_taken', {})
                tot = float(lb.get('total_available', 0.0))
                el = float(lb.get('EL', 0.0))
                nh = float(lb.get('PH', lb.get('NH', 0.0)))
                sl = float(lb.get('SL', 0.0))
                elig = float(ee.get('total_eligible', 33.0))
                taken = float(lt.get('total_taken', 0.0))

                overall_total_leaves += tot
                overall_total_el += el
                overall_total_nh += nh
                overall_total_sl += sl
                overall_total_eligible += elig
                overall_total_taken += taken
                overall_total_emps += 1

        summary = {
            'total_employees': overall_total_emps,
            'total_eligible_leaves': round(overall_total_eligible, 2),
            'total_taken_leaves': round(overall_total_taken, 2),
            'total_available_leaves': round(overall_total_leaves, 2),
            'total_el': round(overall_total_el, 2),
            'total_nh': round(overall_total_nh, 2),
            'total_sl': round(overall_total_sl, 2),
            'filtered_count': len(records),
            'departments': dept_summary
        }

        return Response({
            'isHOD': is_hod,
            'assignedDepartments': hod_assigned_depts if is_hod else [],
            'summary': summary,
            'records': records
        }, status=status.HTTP_200_OK)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def resolve_employee_leave_quota(profile_doc, db=None, target_year=None):
    """
    Evaluates active policy rules from 'leave_policy_rules' to determine the best matching quota
    for an employee profile based on department, designation, and isDoctor flag.
    Returns: (dict(EL, PH, SL, total_eligible), matching_policy_doc)
    """
    import os
    from pymongo import MongoClient

    if target_year is None:
        target_year = _get_leave_year_for_date()
    target_year = int(target_year)

    if db is None:
        from employees.views.common.utils import get_mongo_client
        client = get_mongo_client()
        if not client:
            mongo_uri = os.environ.get('GLOBAL_DB_HOST', 'mongodb://admin:SMRFT%40prod2026@45.252.190.162:27017/')
            client = MongoClient(mongo_uri)
        db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]

    policies_col = db['leave_policy_rules']
    active_policies = list(policies_col.find({'is_active': True}))

    default_quota = {'EL': 12.0, 'PH': 9.0, 'SL': 12.0, 'total_eligible': 33.0}
    if not active_policies:
        return default_quota, None

    emp_dept = str(profile_doc.get('department') or '').strip().lower()
    emp_desig = str(profile_doc.get('designation') or '').strip().lower()
    is_doctor = bool(profile_doc.get('isDoctor'))

    scored_policies = []
    for pol in active_policies:
        pol_dept = str(pol.get('department_code') or 'ALL').strip().lower()
        pol_desig = str(pol.get('designation_code') or 'ALL').strip().lower()
        doc_app = str(pol.get('doctor_applicability') or 'ALL').upper().strip()

        # Doctor match check
        if doc_app == 'DOCTOR_ONLY' and not is_doctor:
            continue
        if doc_app == 'NON_DOCTOR_ONLY' and is_doctor:
            continue

        # Department match check
        if pol_dept != 'all' and pol_dept != emp_dept:
            continue

        # Designation match check
        if pol_desig != 'all' and pol_desig != emp_desig:
            continue

        # Specificity score
        score = 0
        if pol_dept != 'all':
            score += 100
        if pol_desig != 'all':
            score += 50
        if doc_app != 'ALL':
            score += 25
        if pol.get('is_default'):
            score += 1

        scored_policies.append((score, pol))

    if not scored_policies:
        for pol in active_policies:
            if pol.get('is_default'):
                el = float(pol.get('el_quota', 12.0))
                nh = float(pol.get('nh_quota', 9.0))
                sl = float(pol.get('sl_quota', 12.0))
                return {'EL': el, 'PH': nh, 'SL': sl, 'total_eligible': round(el + nh + sl, 2)}, pol
        return default_quota, None

    scored_policies.sort(key=lambda x: x[0], reverse=True)
    best_policy = scored_policies[0][1]

    el = float(best_policy.get('el_quota', 12.0))
    nh = float(best_policy.get('nh_quota', 9.0))
    sl = float(best_policy.get('sl_quota', 12.0))

    # Pro-Rata allocation based on 'EL and NH details to IT main.xlsx' for mid-year joiners
    doj_val = profile_doc.get('doj')
    if doj_val and not is_doctor:
        try:
            doj_dt = None
            if isinstance(doj_val, datetime):
                doj_dt = doj_val
            elif isinstance(doj_val, str):
                for fmt in ['%Y-%m-%d', '%d.%m.%Y', '%d/%m/%Y', '%Y-%m-%d %H:%M:%S']:
                    try:
                        doj_dt = datetime.strptime(doj_val.strip(), fmt)
                        break
                    except ValueError:
                        pass
            if doj_dt and doj_dt.year == target_year:
                m = doj_dt.month
                # Master Excel month-wise prorata quota schedule
                excel_prorata_map = {
                    1: (12.0, 9.0, 12.0),
                    2: (11.0, 7.0, 11.0),
                    3: (10.0, 7.0, 10.0),
                    4: (9.0, 7.0, 9.0),
                    5: (8.0, 5.0, 8.0),
                    6: (7.0, 5.0, 7.0),
                    7: (6.0, 5.0, 6.0),
                    8: (5.0, 5.0, 5.0),
                    9: (4.0, 4.0, 4.0),
                    10: (3.0, 3.0, 3.0),
                    11: (2.0, 2.0, 2.0),
                    12: (1.0, 1.0, 1.0),
                }
                if m in excel_prorata_map:
                    el, nh, sl = excel_prorata_map[m]
        except Exception:
            pass

    return {'EL': el, 'PH': nh, 'SL': sl, 'total_eligible': round(el + nh + sl, 2)}, best_policy


def provision_employee_leave_balance(emp_id, profile_doc=None, force_recalculate=False, client=None, target_year=None):
    """
    Creates or updates the leave balance record in 'employees_leave_balance' for the given employee and target_year.
    Calculates eligible entitlement from leave policy rules and subtracts approved leave taken within target_year.
    """
    import os
    from datetime import datetime
    from pymongo import MongoClient

    try:
        if target_year is None:
            target_year = datetime.now().year
        target_year = int(target_year)
        if client is None:
            from employees.views.common.utils import get_mongo_client
            client = get_mongo_client()
            if not client:
                mongo_uri = os.environ.get('GLOBAL_DB_HOST', 'mongodb://admin:SMRFT%40prod2026@45.252.190.162:27017/')
                client = MongoClient(mongo_uri)

        db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
        coll = db['employees_leave_balance']

        if not profile_doc:
            profile_doc = db['backend_diagnostics_profile'].find_one({'employeeId': str(emp_id).strip()})

        if not profile_doc:
            return None

        target_id = str(profile_doc.get('employeeId') or emp_id).strip()
        emp_name = profile_doc.get('employeeName') or f"{profile_doc.get('first_name', '')} {profile_doc.get('last_name', '')}".strip() or target_id
        raw_dept = profile_doc.get('department') or 'DEPT001'
        raw_desig = profile_doc.get('designation') or 'Staff'
        is_doc = bool(profile_doc.get('isDoctor'))

        # Resolve department friendly name
        dept_obj = db['backend_diagnostics_Departments'].find_one({'$or': [{'department_code': raw_dept}, {'department_name': raw_dept}]})
        dept_name = dept_obj.get('department_name') if dept_obj else raw_dept

        # Resolve designation friendly name
        desig_obj = db['backend_diagnostics_Designation'].find_one({'$or': [{'Designation_code': raw_desig}, {'designation': raw_desig}]})
        desig_name = desig_obj.get('designation') if desig_obj else raw_desig

        quota, matched_policy = resolve_employee_leave_quota(profile_doc, db=db, target_year=target_year)

        # Approved leaves taken calculation strictly within target_year
        taken = {'EL': 0.0, 'PH': 0.0, 'SL': 0.0, 'total_taken': 0.0}
        try:
            from employees.models import LeaveRequest
            approved_leaves = LeaveRequest.objects.filter(employee_id=target_id, status='Approved')
            for req in approved_leaves:
                ltype = str(req.leave_type or '').upper().strip()
                if 'COL' in ltype or 'COMP' in ltype:
                    continue
                days = _split_leave_days_by_year(req.start_date, req.end_date).get(target_year, 0.0)
                if days <= 0:
                    continue
                tkey = 'EL'
                if 'NH' in ltype or 'HOLIDAY' in ltype or 'PH' in ltype:
                    tkey = 'PH'
                elif 'SL' in ltype or 'SICK' in ltype or 'CL' in ltype or 'CASUAL' in ltype:
                    tkey = 'SL'
                taken['total_taken'] += days
                taken[tkey] = taken.get(tkey, 0.0) + days
        except Exception as e:
            print(f"Error calculating taken leaves for {target_id}: {e}")

        nh_quota = quota.get('PH', quota.get('NH', 9.0))
        el_bal = max(0.0, quota['EL'] - taken['EL'])
        nh_bal = max(0.0, nh_quota - taken['PH'])
        sl_bal = max(0.0, quota['SL'] - taken['SL'])
        total_avail = round(el_bal + nh_bal + sl_bal, 2)

        quota_copy = dict(quota)
        quota_copy['PH'] = nh_quota
        quota_copy.pop('NH', None)

        now = datetime.now()
        existing = coll.find_one({'employee_id': target_id, 'as_of_year': target_year})

        if not existing:
            doc_to_save = {
                'employee_id': target_id,
                'employee_code': target_id,
                'employee_name': emp_name,
                'department': dept_name,
                'department_code': raw_dept,
                'designation': desig_name,
                'designation_code': raw_desig,
                'is_doctor': is_doc,
                'doj': profile_doc.get('doj') or '2024-01-01',
                'as_of_year': target_year,
                'policy_id': str(matched_policy.get('_id')) if matched_policy else None,
                'policy_name': matched_policy.get('policy_name') if matched_policy else 'Default Policy',
                'eligible_entitlement': quota_copy,
                'leave_balances': {
                    'EL': el_bal,
                    'PH': nh_bal,
                    'SL': sl_bal,
                    'total_available': total_avail
                },
                'leaves_taken': taken,
                'created_at': now,
                'updated_at': now
            }
            coll.insert_one(doc_to_save)
            return doc_to_save
        else:
            update_payload = {
                'employee_name': emp_name,
                'department': dept_name,
                'department_code': raw_dept,
                'designation': desig_name,
                'designation_code': raw_desig,
                'is_doctor': is_doc,
                'updated_at': now
            }
            if force_recalculate:
                update_payload['policy_id'] = str(matched_policy.get('_id')) if matched_policy else None
                update_payload['policy_name'] = matched_policy.get('policy_name') if matched_policy else 'Default Policy'
                update_payload['eligible_entitlement'] = quota_copy
                update_payload['leave_balances'] = {
                    'EL': el_bal,
                    'PH': nh_bal,
                    'SL': sl_bal,
                    'total_available': total_avail
                }
                update_payload['leaves_taken'] = taken

            coll.update_one({'_id': existing['_id']}, {'$set': update_payload})
            return coll.find_one({'_id': existing['_id']})
    except Exception as exc:
        print(f"Error provisioning leave balance for {emp_id}: {exc}")
        return None


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def leave_policies(request):
    """
    GET: List all configured leave policy rules, along with department/designation lookup lists and stats.
    POST: Create a new leave policy rule.
    """
    import os
    from bson import ObjectId
    from pymongo import MongoClient

    mongo_uri = os.environ.get('GLOBAL_DB_HOST', 'mongodb://admin:SMRFT%40prod2026@45.252.190.162:27017/')
    client = MongoClient(mongo_uri)
    db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
    policies_col = db['leave_policy_rules']

    if request.method == 'GET':
        policies = list(policies_col.find().sort([('is_default', -1), ('created_at', -1)]))
        for p in policies:
            p['id'] = str(p['_id'])
            p['_id'] = str(p['_id'])
            if 'created_at' in p and hasattr(p['created_at'], 'isoformat'):
                p['created_at'] = p['created_at'].isoformat()
            if 'updated_at' in p and hasattr(p['updated_at'], 'isoformat'):
                p['updated_at'] = p['updated_at'].isoformat()

        # Lookup options for Department and Designation
        depts_raw = list(db['backend_diagnostics_Departments'].find({}, {'_id': 0, 'department_code': 1, 'department_name': 1}))
        dept_options = [{'code': d.get('department_code'), 'name': d.get('department_name') or d.get('department_code')} for d in depts_raw if d.get('department_code')]
        dept_options.sort(key=lambda x: x['name'])

        desigs_raw = list(db['backend_diagnostics_Designation'].find({}, {'_id': 0, 'Designation_code': 1, 'designation': 1}))
        desig_options = [{'code': d.get('Designation_code'), 'name': d.get('designation') or d.get('Designation_code')} for d in desigs_raw if d.get('Designation_code')]
        desig_options.sort(key=lambda x: x['name'])

        total_policies = len(policies)
        active_policies = sum(1 for p in policies if p.get('is_active', True))
        total_synced_employees = db['employees_leave_balance'].count_documents({})
        doctor_policies = sum(1 for p in policies if p.get('doctor_applicability') == 'DOCTOR_ONLY')

        prorata_schedule = [
            {'month': 1, 'month_name': 'January', 'el': 12.0, 'nh': 9.0, 'sl': 12.0, 'total': 33.0},
            {'month': 2, 'month_name': 'February', 'el': 11.0, 'nh': 7.0, 'sl': 11.0, 'total': 29.0},
            {'month': 3, 'month_name': 'March', 'el': 10.0, 'nh': 7.0, 'sl': 10.0, 'total': 27.0},
            {'month': 4, 'month_name': 'April', 'el': 9.0, 'nh': 7.0, 'sl': 9.0, 'total': 25.0},
            {'month': 5, 'month_name': 'May', 'el': 8.0, 'nh': 5.0, 'sl': 8.0, 'total': 21.0},
            {'month': 6, 'month_name': 'June', 'el': 7.0, 'nh': 5.0, 'sl': 7.0, 'total': 19.0},
            {'month': 7, 'month_name': 'July', 'el': 6.0, 'nh': 5.0, 'sl': 6.0, 'total': 17.0},
            {'month': 8, 'month_name': 'August', 'el': 5.0, 'nh': 5.0, 'sl': 5.0, 'total': 15.0},
            {'month': 9, 'month_name': 'September', 'el': 4.0, 'nh': 4.0, 'sl': 4.0, 'total': 12.0},
            {'month': 10, 'month_name': 'October', 'el': 3.0, 'nh': 3.0, 'sl': 3.0, 'total': 9.0},
            {'month': 11, 'month_name': 'November', 'el': 2.0, 'nh': 2.0, 'sl': 2.0, 'total': 6.0},
            {'month': 12, 'month_name': 'December', 'el': 1.0, 'nh': 1.0, 'sl': 1.0, 'total': 3.0},
        ]

        excel_path = '/Users/parthibanmurugan/Desktop/Live Projects/HR/EL and NH details updated 10.11.2026 to IT.xlsx'
        if not os.path.exists(excel_path):
            excel_path = '/Users/parthibanmurugan/Desktop/Live Projects/HR/EL and NH details to IT main.xlsx'
        excel_info = {
            'exists': os.path.exists(excel_path),
            'filename': os.path.basename(excel_path),
            'total_employees': 289,
            'total_eligible_leaves': 7870.0,
            'total_used_leaves': 1519.0,
            'total_pending_leaves': 6351.0
        }

        return Response({
            'policies': policies,
            'departments': dept_options,
            'designations': desig_options,
            'prorata_schedule': prorata_schedule,
            'excel_info': excel_info,
            'stats': {
                'total_policies': total_policies,
                'active_policies': active_policies,
                'total_synced_employees': total_synced_employees,
                'doctor_policies': doctor_policies
            }
        }, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data
        policy_name = str(data.get('policy_name', '')).strip()
        if not policy_name:
            return Response({'error': 'Policy Name is required.'}, status=status.HTTP_400_BAD_REQUEST)

        dept_code = str(data.get('department_code') or 'ALL').strip()
        dept_name = str(data.get('department_name') or 'All Departments').strip()
        desig_code = str(data.get('designation_code') or 'ALL').strip()
        desig_name = str(data.get('designation_name') or 'All Designations').strip()
        doctor_app = str(data.get('doctor_applicability') or 'ALL').strip().upper()
        if doctor_app not in ['ALL', 'DOCTOR_ONLY', 'NON_DOCTOR_ONLY']:
            doctor_app = 'ALL'

        try:
            el_quota = float(data.get('el_quota', 12.0))
            nh_quota = float(data.get('nh_quota', 9.0))
            sl_quota = float(data.get('sl_quota', 12.0))
        except (ValueError, TypeError):
            return Response({'error': 'Quota values must be valid numbers.'}, status=status.HTTP_400_BAD_REQUEST)

        total_quota = round(el_quota + nh_quota + sl_quota, 2)
        is_active = bool(data.get('is_active', True))
        is_default = bool(data.get('is_default', False))
        description = str(data.get('description', '')).strip()

        now = datetime.now()
        new_policy = {
            'policy_name': policy_name,
            'department_code': dept_code,
            'department_name': dept_name,
            'designation_code': desig_code,
            'designation_name': desig_name,
            'doctor_applicability': doctor_app,
            'el_quota': el_quota,
            'nh_quota': nh_quota,
            'sl_quota': sl_quota,
            'total_quota': total_quota,
            'description': description,
            'is_active': is_active,
            'is_default': is_default,
            'created_at': now,
            'updated_at': now,
            'created_by': request.data.get('auth_user', 'admin')
        }

        result = policies_col.insert_one(new_policy)
        new_policy['id'] = str(result.inserted_id)
        new_policy['_id'] = str(result.inserted_id)
        new_policy['created_at'] = now.isoformat()
        new_policy['updated_at'] = now.isoformat()

        return Response({
            'success': True,
            'message': f"Policy '{policy_name}' created successfully.",
            'policy': new_policy
        }, status=status.HTTP_201_CREATED)


@api_view(['PUT', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def leave_policy_detail(request, policy_id):
    """
    PUT: Update an existing policy rule.
    DELETE: Delete a policy rule (unless it is the protected system default).
    """
    import os
    from bson import ObjectId
    from pymongo import MongoClient

    mongo_uri = os.environ.get('GLOBAL_DB_HOST', 'mongodb://admin:SMRFT%40prod2026@45.252.190.162:27017/')
    client = MongoClient(mongo_uri)
    db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
    policies_col = db['leave_policy_rules']

    try:
        oid = ObjectId(policy_id)
    except Exception:
        return Response({'error': 'Invalid Policy ID format.'}, status=status.HTTP_400_BAD_REQUEST)

    existing = policies_col.find_one({'_id': oid})
    if not existing:
        return Response({'error': 'Policy rule not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'DELETE':
        if existing.get('is_default'):
            return Response({'error': 'Cannot delete the system Global Standard Default Policy.'}, status=status.HTTP_400_BAD_REQUEST)
        policies_col.delete_one({'_id': oid})
        return Response({'success': True, 'message': 'Policy rule deleted successfully.'}, status=status.HTTP_200_OK)

    elif request.method == 'PUT':
        data = request.data
        update_fields = {'updated_at': datetime.now()}

        if 'policy_name' in data:
            update_fields['policy_name'] = str(data['policy_name']).strip()
        if 'department_code' in data:
            update_fields['department_code'] = str(data['department_code']).strip()
        if 'department_name' in data:
            update_fields['department_name'] = str(data['department_name']).strip()
        if 'designation_code' in data:
            update_fields['designation_code'] = str(data['designation_code']).strip()
        if 'designation_name' in data:
            update_fields['designation_name'] = str(data['designation_name']).strip()
        if 'doctor_applicability' in data:
            doc_app = str(data['doctor_applicability']).strip().upper()
            if doc_app in ['ALL', 'DOCTOR_ONLY', 'NON_DOCTOR_ONLY']:
                update_fields['doctor_applicability'] = doc_app
        if 'description' in data:
            update_fields['description'] = str(data['description']).strip()
        if 'is_active' in data:
            update_fields['is_active'] = bool(data['is_active'])

        el_val = float(data.get('el_quota', existing.get('el_quota', 12.0)))
        nh_val = float(data.get('nh_quota', existing.get('nh_quota', 9.0)))
        sl_val = float(data.get('sl_quota', existing.get('sl_quota', 12.0)))
        update_fields['el_quota'] = el_val
        update_fields['nh_quota'] = nh_val
        update_fields['sl_quota'] = sl_val
        update_fields['total_quota'] = round(el_val + nh_val + sl_val, 2)

        policies_col.update_one({'_id': oid}, {'$set': update_fields})
        updated_doc = policies_col.find_one({'_id': oid})
        updated_doc['id'] = str(updated_doc['_id'])
        updated_doc['_id'] = str(updated_doc['_id'])
        if 'created_at' in updated_doc and hasattr(updated_doc['created_at'], 'isoformat'):
            updated_doc['created_at'] = updated_doc['created_at'].isoformat()
        if 'updated_at' in updated_doc and hasattr(updated_doc['updated_at'], 'isoformat'):
            updated_doc['updated_at'] = updated_doc['updated_at'].isoformat()

        return Response({
            'success': True,
            'message': 'Policy rule updated successfully.',
            'policy': updated_doc
        }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def sync_all_leave_balances(request):
    """
    POST: Synchronizes/re-provisions leave balances for all active employee profiles
    based on master Excel 'EL and NH details to IT main.xlsx' and active policy rules.
    """
    import os
    from datetime import datetime
    from pymongo import MongoClient

    mongo_uri = os.environ.get('GLOBAL_DB_HOST', 'mongodb://admin:SMRFT%40prod2026@45.252.190.162:27017/')
    client = MongoClient(mongo_uri)
    db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
    coll = db['employees_leave_balance']

    department_filter = request.data.get('department_code')
    excel_synced_count = 0
    excel_emp_codes = set()

    # 1. Sync from master Excel file 'latestleave.xlsx' (or fallback) if exists
    from django.conf import settings
    excel_path = os.path.join(settings.BASE_DIR, 'latestleave.xlsx')
    if not os.path.exists(excel_path):
        excel_path = '/Users/parthibanmurugan/Desktop/Live Projects/HR/EL and NH details to IT main.xlsx'
    if os.path.exists(excel_path) and (not department_filter or department_filter == 'ALL'):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(excel_path, data_only=True)
            ws = wb['Final']
            now = datetime.now()
            source_filename = os.path.basename(excel_path)

            for r in range(3, ws.max_row + 1):
                val = ws.cell(r, 2).value
                if not val:
                    continue
                code = str(val).strip()
                if code.endswith('.0'):
                    code = code[:-2]
                excel_emp_codes.add(code)
                name = ws.cell(r, 4).value
                col5_val = ws.cell(r, 5).value
                col6_val = ws.cell(r, 6).value
                desig = col5_val if (col5_val and not any(ch.isdigit() for ch in str(col5_val))) else col6_val
                doj_val = ws.cell(r, 3).value

                used_nh = float(ws.cell(r, 7).value or 0)
                used_el = float(ws.cell(r, 8).value or 0)
                used_sl = float(ws.cell(r, 9).value or 0)

                elig_nh = float(ws.cell(r, 10).value or 0)
                elig_el = float(ws.cell(r, 11).value or 0)
                elig_sl = float(ws.cell(r, 12).value or 0)

                pend_nh = float(ws.cell(r, 13).value or 0)
                pend_el = float(ws.cell(r, 14).value or 0)
                pend_sl = float(ws.cell(r, 15).value or 0)

                existing = coll.find_one({'employee_id': code})
                payload = {
                    'employee_id': code,
                    'employee_code': code,
                    'employee_name': name or (existing.get('employee_name') if existing else code),
                    'designation': desig or (existing.get('designation') if existing else ''),
                    'as_of_year': now.year,
                    'source_file': os.path.basename(excel_path),
                    'eligible_entitlement': {
                        'EL': elig_el,
                        'NH': elig_nh,
                        'SL': elig_sl,
                        'total_eligible': round(elig_el + elig_nh + elig_sl, 2)
                    },
                    'leaves_taken': {
                        'EL': used_el,
                        'NH': used_nh,
                        'SL': used_sl,
                        'total_taken': round(used_el + used_nh + used_sl, 2)
                    },
                    'leave_balances': {
                        'EL': pend_el,
                        'NH': pend_nh,
                        'PH': pend_nh,
                        'SL': pend_sl,
                        'total_available': round(pend_el + pend_nh + pend_sl, 2)
                    },
                    'updated_at': now
                }
                if doj_val:
                    if isinstance(doj_val, datetime):
                        payload['doj'] = doj_val.strftime('%Y-%m-%d')
                    else:
                        payload['doj'] = str(doj_val)

                # Ensure department metadata is populated if missing
                if not existing or not existing.get('department'):
                    prof = db['backend_diagnostics_profile'].find_one({'employeeId': code})
                    if prof:
                        raw_dept = prof.get('department')
                        dept_doc = db['backend_diagnostics_Departments'].find_one({'$or': [{'department_code': raw_dept}, {'department_name': raw_dept}]})
                        payload['department'] = dept_doc.get('department_name') if dept_doc else raw_dept
                        payload['department_code'] = raw_dept
                        payload['raw_department'] = raw_dept
                        payload['designation_code'] = prof.get('designation')
                        payload['is_doctor'] = bool(prof.get('isDoctor'))
                    else:
                        # Fallback from excel columns
                        dept_candidate = str(col6_val or '').strip()
                        if 'nurs' in dept_candidate.lower():
                            payload['department'] = 'Nursing'
                            payload['department_code'] = 'DEPT003'
                        elif dept_candidate:
                            payload['department'] = dept_candidate
                            payload['department_code'] = 'DEPT_AUTO'

                if existing:
                    coll.update_one({'_id': existing['_id']}, {'$set': payload})
                else:
                    payload['created_at'] = now
                    coll.insert_one(payload)
                excel_synced_count += 1
        except Exception as ex_err:
            print("Error syncing master excel in sync_all_leave_balances:", ex_err)

    # 2. Sync remaining profiles in backend_diagnostics_profile (Doctors and new joiners)
    query = {}
    if department_filter and department_filter != 'ALL':
        query['department'] = department_filter

    profiles = list(db['backend_diagnostics_profile'].find(query))
    synced_count = 0
    errors = []

    for prof in profiles:
        emp_id = str(prof.get('employeeId') or '').strip()
        if not emp_id or emp_id in excel_emp_codes:
            continue
        try:
            provision_employee_leave_balance(emp_id, profile_doc=prof, force_recalculate=True, client=client)
            synced_count += 1
        except Exception as e:
            errors.append(f"{emp_id}: {str(e)}")

    total_synced = excel_synced_count + synced_count
    return Response({
        'success': True,
        'message': f"Successfully synchronized {total_synced} employee leave balances ({excel_synced_count} from master Excel + {synced_count} profiles/doctors from policy rules).",
        'excel_synced_count': excel_synced_count,
        'profiles_synced_count': synced_count,
        'total_synced': total_synced,
        'errors_count': len(errors)
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def handover_candidates(request):
    """
    Returns active employees for handover/substitute selection when applying for leave.
    Prioritizes same-department colleagues first; supports ?scope=dept|all and ?search=.
    """
    try:
        from employees.views.common.utils import (
            get_mongo_client,
            get_cached_reference_maps,
            _is_profile_active,
            get_profile_hr_role_and_depts,
        )

        caller_id = str(
            getattr(request, 'authenticated_employee_id', None)
            or request.GET.get('employee_id')
            or ''
        ).strip()
        scope = str(request.GET.get('scope') or 'dept').strip().lower()
        search = str(request.GET.get('search') or '').strip().lower()

        client = get_mongo_client()
        if not client:
            return Response([], status=200)
        db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
        dept_map, desig_map, _ = get_cached_reference_maps()

        caller_dept = ''
        if caller_id:
            caller_prof = get_profile_hr_role_and_depts(caller_id, db=db)
            if caller_prof:
                caller_dept = str(caller_prof.get('department') or '').strip()

        profs = list(db['backend_diagnostics_profile'].find(
            {},
            {'_id': 0, 'employeeId': 1, 'employeeName': 1, 'name': 1, 'department': 1, 'designation': 1, 'is_active': 1, 'status': 1}
        ))

        results = []
        for p in profs:
            if not _is_profile_active(p):
                continue
            eid = str(p.get('employeeId') or '').strip()
            if not eid or eid == caller_id:
                continue
            ename = str(p.get('employeeName') or p.get('name') or eid).strip()
            raw_d = str(p.get('department') or '').strip()
            d_name = dept_map.get(raw_d, raw_d) or 'General'
            raw_des = str(p.get('designation') or '').strip()
            des_name = desig_map.get(raw_des, raw_des)

            same_dept = bool(caller_dept and raw_d and raw_d.lower() == caller_dept.lower())
            if scope == 'dept' and caller_dept and not search and not same_dept:
                continue

            if search:
                hay = f"{eid} {ename} {d_name} {des_name}".lower()
                if search not in hay:
                    continue

            results.append({
                'employee_id': eid,
                'employee_name': ename,
                'department': d_name,
                'department_code': raw_d,
                'designation': des_name,
                'same_dept': same_dept,
            })

        results.sort(key=lambda x: (0 if x['same_dept'] else 1, x['employee_name'].lower()))
        return Response(results, status=200)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)



@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def handover_requests(request):
    """
    Returns leave requests where the logged-in employee is assigned as handover/substitute.
    """
    try:
        from employees.views.common.utils import get_cached_reference_maps, get_mongo_client

        caller_id = str(
            getattr(request, 'authenticated_employee_id', None)
            or request.GET.get('employee_id')
            or ''
        ).strip()
        if not caller_id:
            return Response({"error": "Employee ID is required"}, status=400)

        leaves = list(LeaveRequest.objects.filter(handover_emp_id=caller_id).order_by('-applied_on'))
        emp_ids = [str(l.employee_id).strip() for l in leaves if l.employee_id]
        reg_map = {
            str(r.employee_id).strip(): (r.department or '')
            for r in Register.objects.filter(employee_id__in=emp_ids)
        }
        dept_map, _, _ = get_cached_reference_maps()

        prof_map = {}
        missing = [str(l.employee_id).strip() for l in leaves if l.employee_id and not l.employee_name]
        if missing:
            try:
                client = get_mongo_client()
                if client:
                    global_db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                    for p in global_db['backend_diagnostics_profile'].find({'employeeId': {'$in': missing}}, {'employeeId': 1, 'employeeName': 1}):
                        prof_map[str(p.get('employeeId', '')).strip()] = p.get('employeeName')
            except Exception:
                pass

        avp_emp_ids = set()
        try:
            for reg in Register.objects.all():
                r_role = str(getattr(reg, 'role', '') or '').upper()
                if 'AVP' in r_role and getattr(reg, 'employee_id', None):
                    avp_emp_ids.add(str(reg.employee_id).strip())
        except Exception:
            pass
        try:
            from employees.views.common.utils import get_mongo_client
            client = get_mongo_client()
            if client:
                global_db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                avp_profs = list(global_db['backend_diagnostics_profile'].find(
                    {
                        '$or': [
                            {'primaryRole': {'$in': ['HR-R-AVP', 'AVP']}},
                            {'roles': {'$in': ['HR-R-AVP', 'AVP']}},
                            {'additionalRoles': {'$in': ['HR-R-AVP', 'AVP']}},
                            {'entitlements': {'$in': ['HR-R-AVP', 'AVP']}},
                            {'role': {'$in': ['HR-R-AVP', 'AVP']}},
                        ]
                    },
                    {'employeeId': 1}
                ))
                for p in avp_profs:
                    if p.get('employeeId'):
                        avp_emp_ids.add(str(p.get('employeeId')).strip())
        except Exception:
            pass

        ho_prof_dept_map = _get_profile_dept_map([getattr(l, 'employee_id', '') for l in leaves])
        data = []
        for l in leaves:
            item = _serialize_leave_item(l, resolve_leave_department(l, reg_map, dept_map, ho_prof_dept_map), prof_map)
            item['is_avp_request'] = (
                str(l.employee_id).strip() in avp_emp_ids
                or (l.status or '') == 'Pending Admin'
            )
            item['is_admin_direct'] = ((l.status or '') == 'Pending Admin')
            data.append(item)
        return Response(data, status=200)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)



@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def handover_action(request, leave_id):
    """
    Allows the assigned handover colleague to Accept (Approved) or Decline (Rejected) a leave handover.
    On Accept, advances leave.status into the 3-tier hierarchy (Pending Incharge / Pending HOD / Pending AVP).
    """
    try:
        from django.utils import timezone
        from employees.views.common.utils import get_profile_hr_role_and_depts

        caller_id = str(
            getattr(request, 'authenticated_employee_id', None)
            or request.data.get('employee_id')
            or ''
        ).strip()
        action = str(request.data.get('action') or request.data.get('status') or '').strip()
        remarks = str(request.data.get('remarks') or '').strip()

        if action not in ['Approved', 'Rejected']:
            return Response({"error": "Invalid action. Must be 'Approved' or 'Rejected'."}, status=400)

        leave = LeaveRequest.objects.get(id=leave_id)
        assigned_id = str(getattr(leave, 'handover_emp_id', '') or '').strip()
        if not assigned_id or (caller_id and assigned_id != caller_id):
            return Response({"error": "Only the assigned handover employee can respond to this request."}, status=403)

        if leave.status != 'Pending Handover':
            return Response({"error": f"Handover already processed (current status: {leave.status})."}, status=400)

        ho_prof = get_profile_hr_role_and_depts(assigned_id)
        ho_name = (ho_prof.get('name') if ho_prof else None) or getattr(leave, 'handover_emp_name', None) or assigned_id

        leave.handover_action = action
        leave.handover_remarks = remarks
        leave.handover_date = timezone.now()
        leave.handover_emp_name = ho_name

        if action == 'Approved':
            dept_key = getattr(leave, 'department_id', '') or getattr(leave, 'department', '')
            next_status = _resolve_next_leave_status(leave.employee_id, dept_key)
            leave.status = next_status
            msg = f"Handover accepted by {ho_name}. Leave forwarded to {next_status}."
            notif_title = "Leave Handover Accepted 🤝"
            notif_msg = f"{ho_name} accepted your leave handover ({leave.start_date} to {leave.end_date}). Forwarded for {next_status}."
        else:
            leave.status = 'Rejected'
            leave.reviewed_by_name = ho_name
            msg = f"Handover declined by {ho_name}. Leave request marked Rejected."
            notif_title = "Leave Handover Declined ❌"
            rem_note = f" Remarks: {remarks}" if remarks else ""
            notif_msg = f"{ho_name} declined your leave handover ({leave.start_date} to {leave.end_date}).{rem_note}"

        leave.save()

        # Notify applicant
        try:
            from employees.views.mobile_app.notifications import get_notifications_collection, send_expo_push_notification
            col = get_notifications_collection()
            now_dt = datetime.now()
            col.insert_one({
                "employee_id": str(leave.employee_id),
                "title": notif_title,
                "message": notif_msg,
                "category": "leave",
                "is_read": False,
                "action_url": "",
                "created_at": now_dt.strftime('%Y-%m-%d %H:%M:%S'),
                "created_at_ts": now_dt.timestamp()
            })
            send_expo_push_notification(leave.employee_id, notif_title, notif_msg, {"category": "leave", "leave_id": leave.id})
            if action == 'Approved':
                from employees.views.mobile_app.notifications import notify_pending_approvers
                dept_key = getattr(leave, 'department_id', '') or getattr(leave, 'department', '')
                notify_pending_approvers(
                    leave.status,
                    dept_key,
                    leave.employee_id,
                    "New Leave Request (Handover Accepted) 📋",
                    f"{getattr(leave, 'employee_name', None) or leave.employee_id}'s {leave.leave_type} ({leave.start_date} to {leave.end_date}) is ready for {leave.status} review.",
                    category="leave",
                    extra_data={"leave_id": leave.id},
                )
        except Exception as notif_e:
            print("Handover response notification warning:", notif_e)

        return Response({
            "message": msg,
            "status": leave.status,
            "handover_action": leave.handover_action,
            "handover_emp_name": ho_name,
        }, status=200)
    except LeaveRequest.DoesNotExist:
        return Response({"error": "Leave request not found"}, status=404)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)





@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def cancel_leave(request, leave_id):
    """
    Allows an employee to cancel their own leave request before final approval
    (i.e. while status is Pending / Pending Handover / Pending Incharge / Pending HOD / Pending AVP / Pending Admin).
    """
    try:
        from employees.views.common.utils import get_request_user_approval_context, get_profile_hr_role_and_depts
        ctx = get_request_user_approval_context(request)
        caller_id = str(ctx.get('employee_id') or request.data.get('employee_id') or '').strip()

        leave = LeaveRequest.objects.get(id=leave_id)
        if not caller_id or (str(leave.employee_id).strip() != caller_id and not ctx.get('is_admin')):
            return Response({"error": "You can only cancel your own leave requests."}, status=403)

        current_status = str(leave.status or '').strip()
        if current_status in {'Approved', 'Rejected', 'Cancelled'}:
            return Response(
                {"error": f"Cannot cancel a leave request that is already {current_status}."},
                status=400,
            )

        prof = get_profile_hr_role_and_depts(leave.employee_id)
        emp_name = (prof.get('name') if prof else None) or getattr(leave, 'employee_name', None) or str(leave.employee_id)
        cancel_reason = str(request.data.get('reason') or '').strip()
        if not cancel_reason:
            return Response({"error": "Cancellation reason is required."}, status=400)

        previous_status = current_status
        leave.status = 'Cancelled'
        leave.admin_remarks = cancel_reason
        leave.reviewed_by_name = emp_name
        leave.save()

        # Notify pending handover colleague or pending approver
        if previous_status == 'Pending Handover' and getattr(leave, 'handover_emp_id', None) and getattr(leave, 'handover_action', '') == 'Pending':
            try:
                from employees.views.mobile_app.notifications import get_notifications_collection, send_expo_push_notification
                col = get_notifications_collection()
                now_dt = datetime.now()
                notif_title = "Leave Handover Cancelled"
                notif_msg = f"{emp_name} cancelled their leave request ({leave.start_date} to {leave.end_date})."
                col.insert_one({
                    "employee_id": str(leave.handover_emp_id),
                    "title": notif_title,
                    "message": notif_msg,
                    "category": "leave",
                    "is_read": False,
                    "action_url": "",
                    "created_at": now_dt.strftime('%Y-%m-%d %H:%M:%S'),
                    "created_at_ts": now_dt.timestamp()
                })
                send_expo_push_notification(leave.handover_emp_id, notif_title, notif_msg, {"category": "leave", "leave_id": leave.id})
            except Exception as notif_e:
                print("Cancel leave notification warning:", notif_e)
        elif previous_status.startswith('Pending'):
            try:
                from employees.views.mobile_app.notifications import notify_pending_approvers
                dept_key = getattr(leave, 'department_id', '') or getattr(leave, 'department', '')
                notify_pending_approvers(
                    previous_status,
                    dept_key,
                    leave.employee_id,
                    "Leave Request Cancelled",
                    f"{emp_name} cancelled their {leave.leave_type} request ({leave.start_date} to {leave.end_date}). Reason: {cancel_reason}",
                    category="leave",
                    extra_data={"leave_id": leave.id},
                )
            except Exception as notif_e:
                print("Cancel leave approver notification warning:", notif_e)

        return Response({
            "message": "Leave request cancelled successfully.",
            "status": "Cancelled",
            "id": leave.id,
        }, status=200)
    except LeaveRequest.DoesNotExist:
        return Response({"error": "Leave request not found"}, status=404)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)


def reroute_pending_leaves_for_departments(dept_keys_raw):
    """
    Re-evaluates and re-routes active un-reviewed pending leaves (Pending / Pending AVP / Pending HOD / Pending Incharge)
    for the given department(s) whenever an HOD or Incharge is newly assigned.
    """
    raw = str(dept_keys_raw or '').strip()
    if not raw:
        return 0

    try:
        from employees.views.common.utils import resolve_department_filter, get_department_hr_approvers
        from employees.views.mobile_app.notifications import notify_pending_approvers

        dept_ctx = resolve_department_filter(raw)
        is_match = dept_ctx['is_match']
        matching_emp_ids = dept_ctx['matching_employee_ids'] or set()

        candidates = list(LeaveRequest.objects.filter(
            status__in=['Pending', 'Pending Admin', 'Pending AVP', 'Pending HOD', 'Pending Incharge']
        ))

        updated_count = 0
        for l in candidates:
            if getattr(l, 'hod_action', None) or getattr(l, 'avp_action', None):
                continue

            eid = str(getattr(l, 'employee_id', '') or '').strip()
            if not (
                (matching_emp_ids and eid in matching_emp_ids)
                or is_match(getattr(l, 'department', ''))
                or is_match(getattr(l, 'department_id', ''))
            ):
                continue

            dept_key = getattr(l, 'department_id', '') or getattr(l, 'department', '')
            target_status = _resolve_next_leave_status(eid, dept_key)

            # Never downgrade an Incharge-recommended leave back to Pending Incharge
            if getattr(l, 'incharge_action', None) == 'Approved' and target_status == 'Pending Incharge':
                approvers = get_department_hr_approvers(dept_key) if dept_key else {}
                if approvers.get('has_hod'):
                    target_status = 'Pending HOD'
                elif approvers.get('has_avp'):
                    target_status = 'Pending AVP'
                else:
                    target_status = 'Pending Admin'

            if target_status and target_status != l.status:
                l.status = target_status
                l.save()
                updated_count += 1
                try:
                    emp_label = getattr(l, 'employee_name', None) or eid
                    notify_pending_approvers(
                        target_status,
                        dept_key,
                        eid,
                        "Leave Routed for Your Review 📋",
                        f"{emp_label}'s {l.leave_type} ({l.start_date} to {l.end_date}) has been routed to {target_status}.",
                        category="leave",
                        extra_data={"leave_id": l.id},
                    )
                except Exception:
                    pass
        return updated_count
    except Exception as e:
        print("reroute_pending_leaves_for_departments warning:", e)
        return 0


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def approved_leaves_for_revert(request):
    """
    Admin-only endpoint: lists Approved leave requests with optional filters
    (search, department, from_date, to_date, leave_type) for reverting.
    """
    try:
        from django.db.models import Q
        from employees.views.common.utils import (
            get_request_user_approval_context,
            resolve_department_filter,
            get_cached_reference_maps,
            get_mongo_client,
        )

        ctx = get_request_user_approval_context(request)
        if not ctx.get('is_admin'):
            return Response({"error": "Only Admin can access approved leave revert list."}, status=403)

        search = str(request.GET.get('search') or '').strip()
        department = str(request.GET.get('department') or '').strip()
        from_date = str(request.GET.get('from_date') or '').strip()
        to_date = str(request.GET.get('to_date') or '').strip()
        leave_type = str(request.GET.get('leave_type') or '').strip()

        leaves = LeaveRequest.objects.filter(status='Approved')

        if search:
            leaves = leaves.filter(Q(employee_id__icontains=search) | Q(employee_name__icontains=search))
        if leave_type and leave_type != 'All':
            leaves = leaves.filter(leave_type__icontains=leave_type)
        if department and department != 'All':
            dept_ctx = resolve_department_filter(department)
            q_dept = Q()
            if dept_ctx.get('matching_employee_ids'):
                q_dept |= Q(employee_id__in=dept_ctx['matching_employee_ids'])
            for t in dept_ctx.get('target_terms', []):
                q_dept |= Q(department__icontains=t) | Q(department_id__icontains=t)
            leaves = leaves.filter(q_dept)
        if from_date:
            leaves = leaves.filter(end_date__gte=from_date)
        if to_date:
            leaves = leaves.filter(start_date__lte=to_date)

        leaves = leaves.order_by('-start_date', '-id')[:300]

        emp_ids = [str(l.employee_id).strip() for l in leaves if l.employee_id]
        reg_map = {
            str(r.employee_id).strip(): (r.department or '')
            for r in Register.objects.filter(employee_id__in=emp_ids)
        }
        dept_map, _, _ = get_cached_reference_maps()

        missing_eids = [str(l.employee_id).strip() for l in leaves if l.employee_id and not l.employee_name]
        prof_map = {}
        if missing_eids:
            try:
                client = get_mongo_client()
                if client:
                    global_db = client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                    for p in global_db['backend_diagnostics_profile'].find(
                        {'employeeId': {'$in': missing_eids}},
                        {'employeeId': 1, 'employeeName': 1, 'name': 1}
                    ):
                        eid = str(p.get('employeeId', '')).strip()
                        pname = p.get('employeeName') or p.get('name')
                        if eid and pname:
                            prof_map[eid] = pname
            except Exception:
                pass

        prof_dept_map = _get_profile_dept_map(emp_ids)
        data = [_serialize_leave_item(l, resolve_leave_department(l, reg_map, dept_map, prof_dept_map), prof_map) for l in leaves]
        return Response(data, status=200)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def revert_approved_leave(request, leave_id):
    """
    Admin-only endpoint: reverts an Approved leave request and rolls back:
    1. Leave shift entries in EmployeeShiftSchedule within [start_date, end_date]
    2. Deducted leave balance in Global.employees_leave_balance (for non-COL & start_date >= 2026-11-26)
    3. LeaveRequest status -> Cancelled (default) or Pending (re-opened)
    4. Writes audit log to Global.hr_revert_audit_logs and notifies the employee.
    """
    try:
        from datetime import date as date_cls
        from django.utils import timezone
        from employees.views.common.utils import get_request_user_approval_context, get_mongo_client

        ctx = get_request_user_approval_context(request)
        if not ctx.get('is_admin'):
            return Response({"error": "Only Admin can revert approved leaves."}, status=403)

        reason = str(request.data.get('reason') or '').strip()
        if not reason:
            return Response({"error": "Revert reason is required."}, status=400)

        mode = str(request.data.get('target_status') or 'Cancelled').strip()
        if mode not in ('Cancelled', 'Pending'):
            return Response({"error": "target_status must be 'Cancelled' or 'Pending'."}, status=400)

        leave = LeaveRequest.objects.get(id=leave_id)
        if leave.status != 'Approved':
            return Response({"error": f"Only Approved leaves can be reverted (current status: {leave.status})."}, status=400)

        reg_user = ctx.get('user')
        admin_name = str(
            request.data.get('reviewer_name')
            or (getattr(reg_user, 'name', None) if reg_user else None)
            or 'Admin'
        ).strip()
        admin_id = str(ctx.get('employee_id') or '').strip()
        now_dt = timezone.now()

        mongo_client = None
        try:
            mongo_client = get_mongo_client()
        except Exception:
            mongo_client = None

        # 1. Rollback Duty Roster leave shifts in [start_date, end_date]
        #    If a pre-approval shift snapshot exists, restore the original shift; otherwise delete the leave shift.
        roster_removed = 0
        roster_restored = 0
        snapshot_shifts = {}
        if mongo_client:
            try:
                snap_db = mongo_client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                snap_doc = snap_db['hr_leave_roster_snapshots'].find_one({'leave_id': leave.id})
                if snap_doc and isinstance(snap_doc.get('shifts'), dict):
                    snapshot_shifts = snap_doc['shifts']
            except Exception as snap_e:
                print("Roster snapshot read warning:", snap_e)

        if leave.start_date and leave.end_date:
            emp_obj = Employee.objects.filter(employee_id=str(leave.employee_id).strip()).first()
            if emp_obj:
                leave_shift_names = {'SL', 'EL', 'PH', 'COL', 'CL', 'ML', 'COFF', 'LEAVE'}
                if leave.leave_type:
                    leave_shift_names.add(str(leave.leave_type).strip().upper())
                scheds = EmployeeShiftSchedule.objects.filter(
                    employee=emp_obj,
                    date__gte=leave.start_date,
                    date__lte=leave.end_date,
                ).select_related('shift')
                for sc in scheds:
                    sname = (sc.shift.name if sc.shift else '').strip().upper()
                    if sname in leave_shift_names:
                        date_key = sc.date.strftime('%Y-%m-%d') if hasattr(sc.date, 'strftime') else str(sc.date)
                        prev_shift_id = snapshot_shifts.get(date_key)
                        if prev_shift_id is not None:
                            prev_shift_obj = Shift.objects.filter(id=prev_shift_id).first()
                            if prev_shift_obj:
                                sc.shift = prev_shift_obj
                                sc.save()
                                roster_restored += 1
                                continue
                        sc.delete()
                        roster_removed += 1

        # 2. Rollback Leave Balance in Global.employees_leave_balance
        leave_days = (leave.end_date - leave.start_date).days + 1 if (leave.start_date and leave.end_date) else 1.0
        ltype_upper = str(leave.leave_type or '').upper().strip()
        type_key = None
        if 'NH' in ltype_upper or 'HOLIDAY' in ltype_upper or 'PH' in ltype_upper:
            type_key = 'PH'
        elif 'SL' in ltype_upper or 'SICK' in ltype_upper or 'CL' in ltype_upper or 'CASUAL' in ltype_upper:
            type_key = 'SL'
        elif 'EL' in ltype_upper or 'EARNED' in ltype_upper:
            type_key = 'EL'
        elif 'COL' in ltype_upper or 'COMP' in ltype_upper:
            type_key = None

        balance_restored = 0.0
        days_by_year = _split_leave_days_by_year(leave.start_date, leave.end_date)

        if mongo_client and type_key and days_by_year:
            try:
                global_db = mongo_client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                bal_coll = global_db['employees_leave_balance']
                emp_id_str = str(leave.employee_id).strip()
                for yr, yr_days in days_by_year.items():
                    bal_doc = bal_coll.find_one({'employee_id': emp_id_str, 'as_of_year': yr})
                    if not bal_doc:
                        continue
                    lb = dict(bal_doc.get('leave_balances', {}))
                    if type_key == 'PH':
                        current_val = float(lb.get('PH', lb.get('ph', lb.get('NH', lb.get('nh', 0.0)))))
                        lb.pop('NH', None)
                    else:
                        current_val = float(lb.get(type_key, lb.get(type_key.lower(), 0.0)))
                    new_val = round(current_val + float(yr_days), 2)
                    lb[type_key] = new_val
                    el_v = float(lb.get('EL', 0.0))
                    ph_v = float(lb.get('PH', lb.get('NH', 0.0)))
                    sl_v = float(lb.get('SL', 0.0))
                    lb['total_available'] = round(el_v + ph_v + sl_v, 2)
                    bal_coll.update_one({'_id': bal_doc['_id']}, {'$set': {'leave_balances': lb, 'updated_at': datetime.now()}})
                    balance_restored += float(yr_days)
            except Exception as bal_e:
                print("Error restoring leave balance on revert:", bal_e)

        # 3. Update LeaveRequest status & remarks
        dept_key = getattr(leave, 'department_id', '') or getattr(leave, 'department', '')
        if mode == 'Pending':
            next_status = _resolve_next_leave_status(str(leave.employee_id).strip(), dept_key) or 'Pending HOD'
            if getattr(leave, 'incharge_action', None) == 'Approved' and next_status == 'Pending Incharge':
                next_status = 'Pending HOD'
            leave.status = next_status
            leave.hod_id = ''
            leave.hod_name = ''
            leave.hod_action = ''
            leave.hod_remarks = ''
            leave.hod_date = None
            leave.avp_id = ''
            leave.avp_name = ''
            leave.avp_action = ''
            leave.avp_remarks = ''
            leave.avp_date = None
        else:
            leave.status = 'Cancelled'

        revert_note = f"[Reverted by Admin {admin_name} on {now_dt.strftime('%Y-%m-%d %H:%M')}: {reason}]"
        if mode == 'Cancelled':
            existing_remarks = (getattr(leave, 'hod_remarks', None) or '').strip()
            leave.hod_remarks = f"{existing_remarks} | {revert_note}" if existing_remarks else revert_note
        leave.reviewed_by_name = admin_name
        leave.save()

        # 4. Audit log
        if mongo_client:
            try:
                global_db = mongo_client[os.environ.get('GLOBAL_DB_NAME', 'Global')]
                global_db['hr_revert_audit_logs'].insert_one({
                    "type": "leave",
                    "request_id": str(leave.id),
                    "employee_id": str(leave.employee_id),
                    "employee_name": leave.employee_name or str(leave.employee_id),
                    "leave_type": leave.leave_type,
                    "start_date": str(leave.start_date),
                    "end_date": str(leave.end_date),
                    "previous_status": "Approved",
                    "new_status": leave.status,
                    "reason": reason,
                    "roster_shifts_removed": roster_removed,
                    "balance_restored_days": balance_restored,
                    "reverted_by_id": admin_id,
                    "reverted_by_name": admin_name,
                    "reverted_at": datetime.now(),
                })
            except Exception as audit_e:
                print("Revert audit log warning:", audit_e)

        # 5. Notify Employee
        try:
            from employees.views.mobile_app.notifications import get_notifications_collection, send_expo_push_notification
            col = get_notifications_collection()
            now_local = datetime.now()
            start_str = leave.start_date.strftime('%d %b %Y') if hasattr(leave.start_date, 'strftime') else str(leave.start_date)
            end_str = leave.end_date.strftime('%d %b %Y') if hasattr(leave.end_date, 'strftime') else str(leave.end_date)
            notif_title = "Leave Approval Reverted ⚠️"
            notif_msg = (
                f"Your approved {leave.leave_type} ({start_str} to {end_str}) has been reverted to '{leave.status}' "
                f"by Admin {admin_name}. Reason: {reason}"
            )
            col.insert_one({
                "employee_id": str(leave.employee_id),
                "title": notif_title,
                "message": notif_msg,
                "category": "leave",
                "is_read": False,
                "action_url": "",
                "created_at": now_local.strftime('%Y-%m-%d %H:%M:%S'),
                "created_at_ts": now_local.timestamp(),
            })
            send_expo_push_notification(leave.employee_id, notif_title, notif_msg, {"category": "leave", "leave_id": leave.id})
        except Exception as notif_e:
            print("Revert leave notification warning:", notif_e)

        return Response({
            "message": f"Approved leave reverted to '{leave.status}'.",
            "id": leave.id,
            "status": leave.status,
            "roster_shifts_removed": roster_removed,
            "roster_shifts_restored": roster_restored,
            "balance_restored_days": balance_restored,
        }, status=200)
    except LeaveRequest.DoesNotExist:
        return Response({"error": "Leave request not found."}, status=404)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)
