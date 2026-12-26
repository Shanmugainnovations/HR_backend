import os
import re
from django.http import JsonResponse
from rest_framework.decorators import api_view, permission_classes
from employees.permissions import HasRoleAndDataPermission, HasRolePermission, AllowAny
from datetime import datetime
import zoneinfo
from employees.views.common.utils import get_mongo_client

IST = zoneinfo.ZoneInfo("Asia/Kolkata")


def _get_db():
    client = get_mongo_client()
    db_name = os.environ.get('GLOBAL_DB_NAME', 'Global')
    return client[db_name]


def _get_dept_col():
    return _get_db()['backend_diagnostics_Departments']


def _get_desig_col():
    return _get_db()['backend_diagnostics_Designation']


def _generate_next_code(collection, prefix, code_field):
    docs = list(collection.find({}, {code_field: 1, '_id': 0}))
    max_num = 0
    for d in docs:
        val = d.get(code_field, "")
        if isinstance(val, str) and val.startswith(prefix):
            num_part = val[len(prefix):]
            if num_part.isdigit():
                num = int(num_part)
                if num > max_num:
                    max_num = num
    next_num = max_num + 1
    return f"{prefix}{next_num:03d}"


@api_view(['POST', 'GET'])
@permission_classes([HasRoleAndDataPermission])
def get_data_entitlements(request):
    db = _get_db()
    collection = db['backend_diagnostics_DataEntitlements']
    entitlements_list = list(collection.find({}, {'_id': 0}))
    return JsonResponse({'dataEntitlements': entitlements_list})


@api_view(['POST', 'GET'])
@permission_classes([HasRoleAndDataPermission])
def get_data_departments(request):
    db = _get_db()
    collection = db['backend_diagnostics_Departments']
    data_departments = collection.find({}, {'_id': 0})
    departments_list = []
    for item in data_departments:
        if 'department_code' in item or 'department_name' in item:
            if 'is_active' not in item or item['is_active'] is None:
                item['is_active'] = True
            departments_list.append(item)
    return JsonResponse({'departments': departments_list})


@api_view(['POST', 'GET'])
@permission_classes([HasRoleAndDataPermission])
def get_data_designation(request):
    db = _get_db()
    collection = db['backend_diagnostics_Designation']
    data_designation = collection.find({}, {'_id': 0})
    designation_list = []
    for item in data_designation:
        if 'Designation_code' in item or 'designation' in item:
            if 'is_active' not in item or item['is_active'] is None:
                item['is_active'] = True
            designation_list.append(item)
    return JsonResponse({'designations': designation_list})


@api_view(['POST', 'GET'])
@permission_classes([HasRoleAndDataPermission])
def getprimaryandadditionalrole(request):
    db = _get_db()
    collection = db['backend_diagnostics_RoleMapping']
    get_data = collection.find({"is_active": True}, {'_id': 0})
    data_list = list(get_data)
    return JsonResponse({'designations': data_list})


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def get_next_department_code(request):
    try:
        next_code = _generate_next_code(_get_dept_col(), "DEPT", "department_code")
        return JsonResponse({"department_code": next_code, "data": {"department_code": next_code}})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def get_next_designation_code(request):
    try:
        next_code = _generate_next_code(_get_desig_col(), "DESG", "Designation_code")
        return JsonResponse({"Designation_code": next_code, "data": {"Designation_code": next_code}})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def addnew_department(request):
    try:
        dept_name = request.data.get("department_name")
        dept_code = request.data.get("department_code") or _generate_next_code(_get_dept_col(), "DEPT", "department_code")
        if not dept_name:
            return JsonResponse({"error": "department_name is required"}, status=400)

        user_id = (
            request.data.get("created_by") or
            request.headers.get("auth-user-id") or
            request.headers.get("Auth-User-Id") or
            request.headers.get("X-Employee-ID") or
            request.headers.get("x-employee-id") or
            "system"
        )
        if user_id == "system":
            auth_header = request.headers.get("Authorization") or request.META.get("HTTP_AUTHORIZATION")
            if auth_header:
                try:
                    from employees.token_utils import decode_employee_token
                    payload = decode_employee_token(auth_header)
                    if payload:
                        user_id = payload.get("employeeId") or payload.get("user_id") or payload.get("name") or user_id
                except Exception:
                    pass

        now_iso = datetime.now(IST).isoformat()
        created_date = request.data.get("created_date") or now_iso

        doc = {
            "department_code": dept_code,
            "department_name": dept_name,
            "description": request.data.get("description", dept_name),
            "email": request.data.get("email", ""),
            "is_active": True,
            "created_by": str(user_id),
            "created_date": created_date,
            "lastmodified_by": str(user_id),
            "lastmodified_date": now_iso,
        }
        _get_dept_col().insert_one(doc)
        doc.pop("_id", None)
        return JsonResponse({
            "message": "Department added successfully",
            "department_code": dept_code,
            "department_name": dept_name,
            "data": doc,
            **doc
        }, status=201)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def addnew_designation(request):
    try:
        desig_name = request.data.get("designation")
        desig_code = request.data.get("Designation_code") or _generate_next_code(_get_desig_col(), "DESG", "Designation_code")
        if not desig_name:
            return JsonResponse({"error": "designation is required"}, status=400)

        user_id = (
            request.data.get("created_by") or
            request.headers.get("auth-user-id") or
            request.headers.get("Auth-User-Id") or
            request.headers.get("X-Employee-ID") or
            request.headers.get("x-employee-id") or
            "system"
        )
        if user_id == "system":
            auth_header = request.headers.get("Authorization") or request.META.get("HTTP_AUTHORIZATION")
            if auth_header:
                try:
                    from employees.token_utils import decode_employee_token
                    payload = decode_employee_token(auth_header)
                    if payload:
                        user_id = payload.get("employeeId") or payload.get("user_id") or payload.get("name") or user_id
                except Exception:
                    pass

        now_iso = datetime.now(IST).isoformat()
        created_date = request.data.get("created_date") or now_iso

        doc = {
            "Designation_code": desig_code,
            "designation": desig_name,
            "description": request.data.get("description", desig_name),
            "is_active": True,
            "created_by": str(user_id),
            "created_date": created_date,
            "lastmodified_by": str(user_id),
            "lastmodified_date": now_iso,
        }
        _get_desig_col().insert_one(doc)
        doc.pop("_id", None)
        return JsonResponse({
            "message": "Designation added successfully",
            "Designation_code": desig_code,
            "designation": desig_name,
            "data": doc,
            **doc
        }, status=201)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(['PUT', 'PATCH', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def update_department(request, dept_code):
    try:
        col = _get_dept_col()
        existing = col.find_one({"department_code": dept_code})
        if not existing:
            # Fallback check case-insensitively
            existing = col.find_one({"department_code": {"$regex": f"^{re.escape(dept_code)}$", "$options": "i"}})
            if not existing:
                return JsonResponse({"error": f"Department with code {dept_code} not found"}, status=404)
            dept_code = existing["department_code"]

        update_fields = {}
        if "department_name" in request.data:
            update_fields["department_name"] = request.data["department_name"]
        if "description" in request.data:
            update_fields["description"] = request.data["description"]
        if "email" in request.data:
            update_fields["email"] = request.data["email"]
        if "is_active" in request.data:
            update_fields["is_active"] = bool(request.data["is_active"])

        user_id = (
            request.data.get("lastmodified_by") or
            request.headers.get("auth-user-id") or
            request.headers.get("X-Employee-ID") or
            "system"
        )
        update_fields["lastmodified_by"] = str(user_id)
        update_fields["lastmodified_date"] = datetime.now(IST).isoformat()

        col.update_one({"department_code": dept_code}, {"$set": update_fields})
        updated = col.find_one({"department_code": dept_code}, {"_id": 0})
        return JsonResponse({"message": "Department updated successfully", "data": updated}, status=200)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(['PUT', 'PATCH', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def update_designation(request, desig_code):
    try:
        col = _get_desig_col()
        existing = col.find_one({"$or": [
            {"Designation_code": desig_code},
            {"designation_code": desig_code},
            {"Designation_code": {"$regex": f"^{re.escape(desig_code)}$", "$options": "i"}},
            {"designation_code": {"$regex": f"^{re.escape(desig_code)}$", "$options": "i"}}
        ]})
        if not existing:
            return JsonResponse({"error": f"Designation with code {desig_code} not found"}, status=404)

        code_field = "Designation_code" if "Designation_code" in existing else "designation_code"
        code_val = existing[code_field]

        update_fields = {}
        if "designation" in request.data:
            update_fields["designation"] = request.data["designation"]
        if "description" in request.data:
            update_fields["description"] = request.data["description"]
        if "is_active" in request.data:
            update_fields["is_active"] = bool(request.data["is_active"])

        user_id = (
            request.data.get("lastmodified_by") or
            request.headers.get("auth-user-id") or
            request.headers.get("X-Employee-ID") or
            "system"
        )
        update_fields["lastmodified_by"] = str(user_id)
        update_fields["lastmodified_date"] = datetime.now(IST).isoformat()

        col.update_one({code_field: code_val}, {"$set": update_fields})
        updated = col.find_one({code_field: code_val}, {"_id": 0})
        return JsonResponse({"message": "Designation updated successfully", "data": updated}, status=200)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


def _get_org_col():
    return _get_db()['backend_diagnostics_Organizations']


def _ensure_default_organizations():
    col = _get_org_col()
    if col.count_documents({}) == 0:
        now_iso = datetime.now(IST).isoformat()
        defaults = [
            {"organization_code": "ORG001", "organization_name": "Shanmuga Hospital", "description": "Hospital Staff & Medical", "is_active": True, "created_by": "system", "created_date": now_iso, "lastmodified_by": "system", "lastmodified_date": now_iso},
            {"organization_code": "ORG002", "organization_name": "Shanmuga Innovations", "description": "IT, Software & Innovations", "is_active": True, "created_by": "system", "created_date": now_iso, "lastmodified_by": "system", "lastmodified_date": now_iso},
            {"organization_code": "ORG003", "organization_name": "MDC", "description": "Medical & Allied Health College", "is_active": True, "created_by": "system", "created_date": now_iso, "lastmodified_by": "system", "lastmodified_date": now_iso},
            {"organization_code": "ORG004", "organization_name": "Travellers Inn", "description": "Hospitality & Travellers Inn", "is_active": True, "created_by": "system", "created_date": now_iso, "lastmodified_by": "system", "lastmodified_date": now_iso},
        ]
        col.insert_many(defaults)
    return col


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_data_organizations(request):
    """Returns all active organizations (or all when ?include_inactive=true)."""
    try:
        col = _ensure_default_organizations()
        include_inactive = str(request.GET.get('include_inactive', '')).lower() in ['true', '1', 'yes']
        query = {} if include_inactive else {"is_active": True}
        items = list(col.find(query, {"_id": 0}).sort("organization_code", 1))
        return JsonResponse(items, safe=False, status=200)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def addnew_organization(request):
    """Creates a new Organization / Entity with auto-generated ORGxxx code."""
    try:
        col = _ensure_default_organizations()
        org_name = str(request.data.get("organization_name") or request.data.get("name") or "").strip()
        description = str(request.data.get("description") or "").strip()
        if not org_name:
            return JsonResponse({"error": "Organization name is required."}, status=400)

        existing = col.find_one({"organization_name": {"$regex": f"^{re.escape(org_name)}$", "$options": "i"}})
        if existing:
            return JsonResponse({"error": f"Organization '{org_name}' already exists."}, status=400)

        org_code = _generate_next_code(col, "ORG", "organization_code")
        user_id = (
            request.data.get("created_by") or
            request.headers.get("auth-user-id") or
            request.headers.get("X-Employee-ID") or
            "system"
        )
        now_iso = datetime.now(IST).isoformat()
        doc = {
            "organization_code": org_code,
            "organization_name": org_name,
            "description": description,
            "is_active": True,
            "created_by": str(user_id),
            "created_date": now_iso,
            "lastmodified_by": str(user_id),
            "lastmodified_date": now_iso,
        }
        col.insert_one(doc)
        doc.pop("_id", None)
        return JsonResponse({"message": "Organization created successfully", "data": doc}, status=201)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(['PUT', 'PATCH', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def update_organization(request, org_code):
    """Updates an existing Organization name, description, or active status."""
    try:
        col = _ensure_default_organizations()
        existing = col.find_one({"organization_code": {"$regex": f"^{re.escape(org_code)}$", "$options": "i"}})
        if not existing:
            return JsonResponse({"error": f"Organization with code {org_code} not found"}, status=404)

        old_name = existing.get("organization_name", "")
        org_code = existing["organization_code"]
        update_fields = {}
        if "organization_name" in request.data:
            new_name = str(request.data["organization_name"]).strip()
            if not new_name:
                return JsonResponse({"error": "Organization name cannot be empty"}, status=400)
            update_fields["organization_name"] = new_name
        if "description" in request.data:
            update_fields["description"] = str(request.data["description"]).strip()
        if "is_active" in request.data:
            update_fields["is_active"] = bool(request.data["is_active"])

        user_id = (
            request.data.get("lastmodified_by") or
            request.headers.get("auth-user-id") or
            request.headers.get("X-Employee-ID") or
            "system"
        )
        update_fields["lastmodified_by"] = str(user_id)
        update_fields["lastmodified_date"] = datetime.now(IST).isoformat()

        col.update_one({"organization_code": org_code}, {"$set": update_fields})
        if "organization_name" in update_fields and update_fields["organization_name"] != old_name:
            db = _get_db()
            db['backend_diagnostics_profile'].update_many(
                {"organizationCode": org_code},
                {"$set": {"organizationUnit": update_fields["organization_name"]}}
            )
            db['backend_diagnostics_payroll'].update_many(
                {"organizationCode": org_code, "status": "Draft"},
                {"$set": {"organizationUnit": update_fields["organization_name"]}}
            )
        updated = col.find_one({"organization_code": org_code}, {"_id": 0})
        return JsonResponse({"message": "Organization updated successfully", "data": updated}, status=200)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def bulk_assign_organization(request):
    """Assigns an Organization Unit to one or more existing employees."""
    try:
        db = _get_db()
        org_col = _ensure_default_organizations()
        emp_ids = request.data.get("employeeIds") or request.data.get("employee_ids") or []
        org_code = str(request.data.get("organizationCode") or "").strip()
        org_name = str(request.data.get("organizationUnit") or request.data.get("organization_name") or "").strip()

        if not emp_ids or not isinstance(emp_ids, list):
            return JsonResponse({"error": "employeeIds list is required."}, status=400)
        if not org_code and not org_name:
            return JsonResponse({"error": "organizationCode or organizationUnit is required."}, status=400)

        org_doc = None
        if org_code:
            org_doc = org_col.find_one({"organization_code": {"$regex": f"^{re.escape(org_code)}$", "$options": "i"}})
        elif org_name:
            org_doc = org_col.find_one({"organization_name": {"$regex": f"^{re.escape(org_name)}$", "$options": "i"}})

        if org_doc:
            org_code = org_doc["organization_code"]
            org_name = org_doc["organization_name"]

        clean_ids = [str(eid).strip() for eid in emp_ids if str(eid).strip()]
        res = db['backend_diagnostics_profile'].update_many(
            {"employeeId": {"$in": clean_ids}},
            {"$set": {
                "organizationCode": org_code,
                "organizationUnit": org_name,
                "lastmodified_date": datetime.now(IST).isoformat(),
            }}
        )
        # Keep existing Draft payroll records in sync
        db['backend_diagnostics_payroll'].update_many(
            {"employeeId": {"$in": clean_ids}, "status": "Draft"},
            {"$set": {"organizationCode": org_code, "organizationUnit": org_name}}
        )
        return JsonResponse({
            "success": True,
            "message": f"Assigned '{org_name}' to {res.modified_count} employee(s).",
            "matchedCount": res.matched_count,
            "modifiedCount": res.modified_count,
            "organizationCode": org_code,
            "organizationUnit": org_name,
        }, status=200)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


