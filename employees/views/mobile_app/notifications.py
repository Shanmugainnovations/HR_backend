from rest_framework.decorators import api_view, permission_classes
from employees.permissions import HasRoleAndDataPermission
from rest_framework.response import Response
from rest_framework import status
import os
from datetime import datetime
from employees.views.common.utils import get_mongo_client

from employees.decorators import token_required

def get_notifications_collection():
    client = get_mongo_client()
    from django.conf import settings
    default_db = getattr(settings, 'DATABASES', {}).get('default', {}).get('NAME', 'Global')
    db_name = os.environ.get("HR_DB_NAME") or os.environ.get("GLOBAL_DB_NAME") or default_db
    db = client[db_name]
    return db['employees_notification']


def create_in_app_notification(employee_id, title, message, category='general', action_url=''):
    """Helper to insert an in-app notification for a given employee"""
    try:
        col = get_notifications_collection()
        now_dt = datetime.now()
        doc = {
            "employee_id": str(employee_id),
            "title": title,
            "message": message,
            "category": category,
            "is_read": False,
            "action_url": action_url,
            "created_at": now_dt.strftime('%Y-%m-%d %H:%M:%S'),
            "created_at_ts": now_dt.timestamp()
        }
        return col.insert_one(doc)
    except Exception as e:
        print("Error creating in-app notification:", e)
        return None


def send_expo_push_notification(employee_ids, title, body, data=None):
    """
    Sends real-time Expo system push notifications to mobile devices via Expo HTTP Push API.
    Supports both employees_push_tokens and backend_diagnostics_push_tokens.
    """
    if isinstance(employee_ids, (str, int)):
        employee_ids = [str(employee_ids)]
    else:
        employee_ids = [str(eid) for eid in employee_ids if eid]

    if not employee_ids:
        return

    try:
        import requests
        db = get_notifications_collection().database
        col = db['employees_push_tokens']
        
        emp_matches = []
        for eid in employee_ids:
            emp_matches.append(str(eid))
            if str(eid).isdigit():
                emp_matches.append(int(eid))

        # 1. Fetch from employees_push_tokens - latest updated first
        tokens_docs = list(col.find({"employee_id": {"$in": emp_matches}}).sort("updated_at_ts", -1))
        
        # Deduplicate to strictly the latest active token per employee to prevent duplicate alerts
        seen_emps = set()
        push_tokens = []
        for doc in tokens_docs:
            eid = str(doc.get('employee_id', ''))
            tok = doc.get('push_token')
            if tok and eid not in seen_emps:
                seen_emps.add(eid)
                push_tokens.append(tok)

        # 2. Fallback to backend_diagnostics_push_tokens ONLY for employees with no active token in employees_push_tokens
        missing_emps = [e for e in emp_matches if str(e) not in seen_emps]
        if missing_emps:
            try:
                diag_col = db['backend_diagnostics_push_tokens']
                diag_docs = list(diag_col.find({"employee_id": {"$in": missing_emps}}, {"expo_push_token": 1}))
                for d in diag_docs:
                    if d.get('expo_push_token') and d.get('expo_push_token') not in push_tokens:
                        push_tokens.append(d['expo_push_token'])
            except Exception:
                pass

        push_tokens = list(set(push_tokens))

        if not push_tokens:
            print(f"No active push tokens found for employees {employee_ids}")
            return

        # Separate valid Expo Push Tokens from raw native device tokens
        valid_expo_tokens = [
            t for t in push_tokens
            if isinstance(t, str) and (t.startswith('ExponentPushToken') or t.startswith('ExpoPushToken'))
        ]

        if not valid_expo_tokens:
            print(f"Tokens found for {employee_ids}, but none are in ExponentPushToken[...] format: {push_tokens}")
            # Still attempt delivery if any token looks like push token
            valid_expo_tokens = push_tokens

        messages = []
        for token in valid_expo_tokens:
            messages.append({
                "to": token,
                "title": title,
                "body": body,
                "sound": "default",
                "priority": "high",
                "channelId": "default",
                "interruptionLevel": "active",
                "_displayInForeground": True,
                "badge": 1,
                "data": data or {}
            })

        # Expo accepts at most 100 messages per request
        def _chunk_messages(lst, chunk_size=100):
            for i in range(0, len(lst), chunk_size):
                yield lst[i:i + chunk_size]

        total_sent = 0
        for chunk in _chunk_messages(messages, 100):
            response = requests.post(
                "https://exp.host/--/api/v2/push/send",
                json=chunk,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                    "Content-Type": "application/json",
                },
                timeout=10
            )
            total_sent += len(chunk)
            print(f"[ExpoPush] Dispatched chunk ({len(chunk)} tokens, cumulative: {total_sent}/{len(messages)}). Status: {response.status_code}")
            try:
                resp_json = response.json()
                for ticket in (resp_json.get("data") or []):
                    if isinstance(ticket, dict) and ticket.get("status") == "error":
                        print(f"[ExpoPush] Ticket error: {ticket.get('message')} | details={ticket.get('details')}")
            except Exception:
                pass
    except Exception as err:
        print("Error sending Expo push notification:", err)


def notify_pending_approvers(status_str, dept_key, applicant_id, title, message, category="leave", extra_data=None):
    """
    Sends in-app + Expo push notifications to the active approvers (Incharge / HOD / AVP / Admin)
    responsible for the given pending status and department.
    """
    try:
        from employees.views.common.utils import get_department_hr_approvers
        from employees.models import Register

        st = str(status_str or '').strip()
        target_ids = set()

        if st == 'Pending Incharge':
            info = get_department_hr_approvers(dept_key) if dept_key else {}
            for i in (info.get('incharges') or []):
                eid_val = i.get('employeeId') or i.get('employee_id') if isinstance(i, dict) else i
                if eid_val:
                    target_ids.add(str(eid_val).strip())
        elif st == 'Pending HOD':
            info = get_department_hr_approvers(dept_key) if dept_key else {}
            for i in (info.get('hods') or []):
                eid_val = i.get('employeeId') or i.get('employee_id') if isinstance(i, dict) else i
                if eid_val:
                    target_ids.add(str(eid_val).strip())
        elif st == 'Pending AVP':
            for r in Register.objects.all():
                if 'AVP' in str(getattr(r, 'role', '') or '').upper() and getattr(r, 'employee_id', None):
                    target_ids.add(str(r.employee_id).strip())
            try:
                db = get_notifications_collection().database
                for p in db['backend_diagnostics_profile'].find(
                    {'$or': [{'primaryRole': {'$in': ['HR-R-AVP', 'AVP']}}, {'additionalRoles': {'$in': ['HR-R-AVP', 'AVP']}}]},
                    {'employeeId': 1}
                ):
                    if p.get('employeeId'):
                        target_ids.add(str(p['employeeId']).strip())
            except Exception:
                pass
        elif st == 'Pending Admin':
            for r in Register.objects.all():
                r_up = str(getattr(r, 'role', '') or '').upper()
                if r_up in {'SD-R-HR', 'HR-ADMIN', 'ADMIN', 'HR'} and getattr(r, 'employee_id', None):
                    target_ids.add(str(r.employee_id).strip())
            try:
                db = get_notifications_collection().database
                for p in db['backend_diagnostics_profile'].find(
                    {'$or': [{'primaryRole': {'$in': ['SD-R-HR', 'HR-ADMIN', 'ADMIN']}}, {'additionalRoles': {'$in': ['SD-R-HR', 'HR-ADMIN', 'ADMIN']}}]},
                    {'employeeId': 1}
                ):
                    if p.get('employeeId'):
                        target_ids.add(str(p['employeeId']).strip())
            except Exception:
                pass

        applicant_str = str(applicant_id or '').strip()
        target_ids.discard(applicant_str)
        target_ids.discard('')

        if not target_ids:
            return

        for eid in target_ids:
            create_in_app_notification(
                employee_id=eid,
                title=title,
                message=message,
                category=category,
            )

        payload_data = {"category": category}
        if isinstance(extra_data, dict):
            payload_data.update(extra_data)
        send_expo_push_notification(list(target_ids), title, message, payload_data)
    except Exception as e:
        print("notify_pending_approvers warning:", e)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def register_push_token(request):
    """
    Registers or updates an employee's mobile push token.
    Permits soft auth so device registration never fails silently on launch.
    """
    emp_id = getattr(request, 'authenticated_employee_id', None) or request.data.get('employee_id')
    push_token = request.data.get('push_token')
    platform_name = request.data.get('platform', 'android')
    device_name = request.data.get('device_name', '')

    if not emp_id or not push_token:
        return Response({"error": "employee_id and push_token are required"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        col = get_notifications_collection().database['employees_push_tokens']
        now_dt = datetime.now()

        # Remove stale/old tokens for this employee to prevent duplicate push delivery
        col.delete_many({
            "employee_id": str(emp_id),
            "push_token": {"$ne": push_token}
        })

        col.update_one(
            {"employee_id": str(emp_id), "push_token": push_token},
            {"$set": {
                "employee_id": str(emp_id),
                "push_token": push_token,
                "platform": platform_name,
                "device_name": device_name,
                "updated_at": now_dt.strftime('%Y-%m-%d %H:%M:%S'),
                "updated_at_ts": now_dt.timestamp()
            }},
            upsert=True
        )
        return Response({"success": True, "message": "Push token registered successfully"})
    except Exception as e:
        print("Error registering push token:", e)
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
@token_required
def get_employee_notifications(request):
    emp_id = getattr(request, 'authenticated_employee_id', None) or request.query_params.get('employee_id')

    if not emp_id:
        return Response({"error": "employee_id query parameter is required"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        col = get_notifications_collection()
        emp_match = [str(emp_id)]
        if str(emp_id).isdigit():
            emp_match.append(int(emp_id))

        docs = list(col.find({"employee_id": {"$in": emp_match}}).sort([("_id", -1)]))

        data = []
        unread_count = 0
        for doc in docs:
            if not doc.get('is_read', False):
                unread_count += 1
            data.append({
                "id": str(doc.get('_id')),
                "title": doc.get('title', ''),
                "message": doc.get('message', ''),
                "category": doc.get('category', 'general'),
                "is_read": doc.get('is_read', False),
                "action_url": doc.get('action_url', ''),
                "created_at": doc.get('created_at', ''),
            })

        return Response({
            "employee_id": str(emp_id),
            "unread_count": unread_count,
            "notifications": data
        })
    except Exception as e:
        print("Error fetching notifications via PyMongo", e)
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
@token_required
def mark_notifications_read(request):
    emp_id = getattr(request, 'authenticated_employee_id', None) or request.data.get('employee_id')
    notification_id = request.data.get('notification_id')
    mark_all = request.data.get('mark_all', False)

    if not emp_id:
        return Response({"error": "employee_id is required"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        col = get_notifications_collection()
        if mark_all:
            emp_match = [str(emp_id)]
            if str(emp_id).isdigit(): emp_match.append(int(emp_id))
            res = col.update_many({"employee_id": {"$in": emp_match}, "is_read": False}, {"$set": {"is_read": True}})
            return Response({"message": "All notifications marked as read", "updated_count": res.modified_count})

        if notification_id:
            from bson import ObjectId
            query = {}
            try:
                query["_id"] = ObjectId(notification_id)
            except Exception:
                query["_id"] = notification_id

            col.update_one(query, {"$set": {"is_read": True}})
            return Response({"message": "Notification marked as read", "notification_id": notification_id})

        return Response({"error": "Either notification_id or mark_all parameter is required"}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
@token_required
def clear_notifications(request):
    emp_id = getattr(request, 'authenticated_employee_id', None) or request.data.get('employee_id')
    notification_id = request.data.get('notification_id')
    clear_all = request.data.get('clear_all', False)

    if not emp_id:
        return Response({"error": "employee_id is required"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        col = get_notifications_collection()
        if clear_all:
            emp_match = [str(emp_id)]
            if str(emp_id).isdigit(): emp_match.append(int(emp_id))
            res = col.delete_many({"employee_id": {"$in": emp_match}})
            return Response({"message": "All notifications cleared", "deleted_count": res.deleted_count})

        if notification_id:
            from bson import ObjectId
            query = {}
            try:
                query["_id"] = ObjectId(notification_id)
            except Exception:
                query["_id"] = notification_id

            col.delete_one(query)
            return Response({"message": "Notification cleared", "notification_id": notification_id})

        return Response({"error": "Either notification_id or clear_all parameter is required"}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
@token_required
def get_unread_count(request):
    emp_id = getattr(request, 'authenticated_employee_id', None) or request.query_params.get('employee_id')

    if not emp_id:
        return Response({"error": "employee_id query parameter is required"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        col = get_notifications_collection()
        emp_match = [str(emp_id)]
        if str(emp_id).isdigit(): emp_match.append(int(emp_id))

        count = col.count_documents({"employee_id": {"$in": emp_match}, "is_read": False})
        latest_doc = col.find_one({"employee_id": {"$in": emp_match}, "is_read": False}, sort=[("_id", -1)])
        latest_info = None
        if latest_doc:
            latest_info = {
                "id": str(latest_doc.get('_id')),
                "title": latest_doc.get('title', ''),
                "message": latest_doc.get('message', ''),
                "category": latest_doc.get('category', 'general')
            }
        return Response({"employee_id": str(emp_id), "unread_count": count, "latest_unread": latest_info})
    except Exception as e:
        return Response({"unread_count": 0, "latest_unread": None})


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
@token_required
def send_admin_notification(request):
    """
    Admin Broadcast Notification API: Sends targeted or broadcast notifications
    to all employees, specific department, or single employee.
    """
    target_type = request.data.get('target_type', 'all')  # 'all', 'department', 'employee'
    target_dept = request.data.get('department_name') or request.data.get('department')
    target_emp = request.data.get('employee_id')
    title = request.data.get('title')
    message = request.data.get('message')
    category = request.data.get('category', 'announcement')

    if not title or not message:
        return Response({"error": "Title and Message are required"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        col = get_notifications_collection()
        now_dt = datetime.now()
        now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')
        now_ts = now_dt.timestamp()

        emp_ids = []

        if target_type == 'employee':
            if not target_emp:
                return Response({"error": "Target employee_id is required"}, status=status.HTTP_400_BAD_REQUEST)
            emp_ids = [str(target_emp)]

        elif target_type == 'department':
            if not target_dept:
                return Response({"error": "Target department is required"}, status=status.HTTP_400_BAD_REQUEST)
            try:
                db = col.database
                p_docs = list(db['backend_diagnostics_profile'].find(
                    {"department": {"$regex": target_dept, "$options": "i"}},
                    {"employeeId": 1, "_id": 0}
                ))
                emp_ids = [str(d['employeeId']) for d in p_docs if d.get('employeeId')]
            except Exception:
                pass
            if not emp_ids:
                from employees.models import Register
                users = Register.objects.filter(department__icontains=target_dept).values_list('employee_id', flat=True)
                emp_ids = [str(eid) for eid in users if eid]

        else:  # 'all'
            try:
                db = col.database
                p_docs = list(db['backend_diagnostics_profile'].find({}, {"employeeId": 1, "_id": 0}))
                emp_ids = [str(d['employeeId']) for d in p_docs if d.get('employeeId')]
            except Exception:
                pass
            if not emp_ids:
                from employees.models import Profile, Register
                emp_ids = list(Profile.objects.all().values_list('employeeId', flat=True)) or list(Register.objects.all().values_list('employee_id', flat=True))
                emp_ids = [str(eid) for eid in emp_ids if eid]

        if not emp_ids:
            return Response({"error": "No matching employees found for target selection"}, status=status.HTTP_404_NOT_FOUND)

        is_popup = request.data.get('is_popup', False)
        documents = []
        for eid in set(emp_ids):
            documents.append({
                "employee_id": str(eid),
                "title": title,
                "message": message,
                "category": category,
                "is_read": False,
                "is_popup": bool(is_popup),
                "action_url": "",
                "created_at": now_str,
                "created_at_ts": now_ts,
                "sent_by": request.data.get('sent_by', 'Admin')
            })

        if documents:
            col.insert_many(documents)

        # Trigger real-time mobile push notifications
        try:
            send_expo_push_notification(emp_ids, title, message, {"category": category})
        except Exception as push_err:
            print("Failed to dispatch push notification", push_err)

        return Response({
            "success": True,
            "message": f"Notification successfully sent to {len(documents)} employee(s).",
            "sent_count": len(documents)
        }, status=status.HTTP_201_CREATED)

    except Exception as e:
        print("Error sending admin notification", e)
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
@token_required
def get_active_popup_announcement(request):
    """
    Returns the latest unread Flash News / Emergency Announcement popup targeting this employee.
    """
    emp_id = getattr(request, 'authenticated_employee_id', None) or request.query_params.get('employee_id')

    if not emp_id:
        return Response({"error": "employee_id query parameter is required"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        col = get_notifications_collection()
        emp_match = [str(emp_id)]
        if str(emp_id).isdigit():
            emp_match.append(int(emp_id))

        doc = col.find_one(
            {"employee_id": {"$in": emp_match}, "is_popup": True, "is_read": False},
            sort=[("_id", -1)]
        )

        if not doc:
            return Response({"active_popup": None})

        return Response({
            "active_popup": {
                "id": str(doc.get('_id')),
                "title": doc.get('title', ''),
                "message": doc.get('message', ''),
                "category": doc.get('category', 'announcement'),
                "created_at": doc.get('created_at', ''),
                "sent_by": doc.get('sent_by', 'Admin')
            }
        })
    except Exception as e:
        print("Error fetching active popup announcement", e)
        return Response({"active_popup": None})


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_attendance_push_status(request):
    """Returns listener status, counts, and recent delivery logs."""
    from employees.services.attendance_listener import get_service_status
    data = get_service_status()
    return Response(data, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def toggle_attendance_push(request):
    """Enables or disables automatic attendance push notifications."""
    enabled = request.data.get('enabled')
    if enabled is None:
        return Response({"error": "enabled field (boolean) is required"}, status=status.HTTP_400_BAD_REQUEST)
    from employees.services.attendance_listener import set_service_enabled
    success = set_service_enabled(bool(enabled))
    if success:
        return Response({"success": True, "enabled": bool(enabled), "message": f"Attendance push notifications {'enabled' if enabled else 'disabled'}"})
    return Response({"error": "Failed to update setting"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


