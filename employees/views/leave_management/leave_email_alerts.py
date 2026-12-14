import os
import re
import uuid
import threading
from datetime import datetime

from django.conf import settings
from django.core.mail import send_mail
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from employees.permissions import HasRoleAndDataPermission
from employees.views.common.utils import get_mongo_client, get_request_user_approval_context


EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _get_rules_collection():
    client = get_mongo_client()
    db_name = os.environ.get('GLOBAL_DB_NAME', 'Global')
    return client[db_name]['leave_email_alert_rules']


def _get_email_logs_collection():
    client = get_mongo_client()
    db_name = os.environ.get('GLOBAL_DB_NAME', 'Global')
    return client[db_name]['leave_email_alert_logs']


def _log_email_send(event_type, subject, recipients, send_status, error_msg="", leave_obj=None):
    try:
        import pytz
        ist_now = datetime.now(pytz.timezone('Asia/Kolkata'))
        col = _get_email_logs_collection()
        col.insert_one({
            "log_id": f"elog-{uuid.uuid4().hex[:10]}",
            "event_type": event_type,
            "subject": subject,
            "recipients": list(recipients or []),
            "status": send_status,
            "error": str(error_msg or ""),
            "leave_id": getattr(leave_obj, 'id', None) if leave_obj else None,
            "employee_id": str(getattr(leave_obj, 'employee_id', '') or '') if leave_obj else "",
            "employee_name": str(getattr(leave_obj, 'employee_name', '') or '') if leave_obj else "",
            "sent_at": ist_now.strftime('%d %b %Y, %I:%M %p'),
            "sent_at_ts": ist_now.timestamp(),
        })
    except Exception as log_err:
        print("LeaveEmailAlert log warning:", log_err)


def _parse_email_list(raw):
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        items = re.split(r'[,\n;]+', raw)
    else:
        items = []
    cleaned = []
    seen = set()
    for e in items:
        s = str(e or '').strip()
        if s and EMAIL_REGEX.match(s) and s.lower() not in seen:
            seen.add(s.lower())
            cleaned.append(s)
    return cleaned


def _serialize_rule(doc):
    return {
        "rule_id": doc.get("rule_id") or str(doc.get("_id", "")),
        "name": doc.get("name") or "Leave Alert Rule",
        "enabled": bool(doc.get("enabled", True)),
        "watched_employee_ids": [str(x).strip() for x in (doc.get("watched_employee_ids") or []) if x],
        "recipient_emails": doc.get("recipient_emails") or [],
        "trigger_on_apply": bool(doc.get("trigger_on_apply", False)),
        "trigger_on_approve": bool(doc.get("trigger_on_approve", True)),
        "trigger_on_cancel": bool(doc.get("trigger_on_cancel", False)),
        "updated_by": doc.get("updated_by") or "",
        "updated_at": doc.get("updated_at") or "",
    }


def _send_email_async(subject, plain_text, html_body, recipients, event_type="approved", leave_obj=None):
    def _worker():
        try:
            send_mail(
                subject=subject,
                message=plain_text,
                from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@shanmugahospital.com"),
                recipient_list=recipients,
                html_message=html_body,
                fail_silently=False,
            )
            _log_email_send(event_type, subject, recipients, "Sent", "", leave_obj=leave_obj)
            print(f"[LeaveEmailAlert] Sent '{subject}' to {recipients}")
        except Exception as err:
            _log_email_send(event_type, subject, recipients, "Failed", str(err), leave_obj=leave_obj)
            print(f"[LeaveEmailAlert] Failed sending '{subject}' to {recipients}: {err}")

    t = threading.Thread(target=_worker, daemon=True)
    t.start()


def trigger_leave_email_alerts(leave_obj, event_type="approved", approver_name=""):
    """
    Matches enabled rules in Global.leave_email_alert_rules for the leave applicant
    and dispatches HTML email notifications asynchronously to configured recipients.
    """
    try:
        emp_id = str(getattr(leave_obj, 'employee_id', '') or '').strip()
        if not emp_id:
            return 0

        col = _get_rules_collection()
        rules = list(col.find({"enabled": True}))
        if not rules:
            return 0

        recipients = []
        seen = set()
        for r in rules:
            watched = {str(x).strip() for x in (r.get("watched_employee_ids") or []) if x}
            if emp_id not in watched:
                continue

            if event_type == "applied" and not r.get("trigger_on_apply", False):
                continue
            elif event_type == "approved" and not r.get("trigger_on_approve", True):
                continue
            elif event_type == "cancelled" and not r.get("trigger_on_cancel", False):
                continue

            for em in (r.get("recipient_emails") or []):
                em_clean = str(em or '').strip()
                if em_clean and em_clean.lower() not in seen:
                    seen.add(em_clean.lower())
                    recipients.append(em_clean)

        if not recipients:
            return 0

        emp_name = getattr(leave_obj, 'employee_name', None) or emp_id
        dept = getattr(leave_obj, 'department', None) or getattr(leave_obj, 'department_id', None) or 'General'
        leave_type = getattr(leave_obj, 'leave_type', '') or 'Leave'
        start_d = str(getattr(leave_obj, 'start_date', '') or '')
        end_d = str(getattr(leave_obj, 'end_date', '') or start_d)
        reason = getattr(leave_obj, 'reason', '') or '-'
        ho_name = getattr(leave_obj, 'handover_emp_name', None) or 'Not Assigned'
        status_str = getattr(leave_obj, 'status', '') or event_type.title()

        action_label = "Leave Approved" if event_type == "approved" else ("Leave Applied" if event_type == "applied" else "Leave Cancelled")
        subject = f"[Shanmuga HR] {action_label}: {emp_name} ({emp_id}) — {start_d}"
        approver_line = f"<p><strong>Approved By:</strong> {approver_name}</p>" if approver_name else ""

        html_body = f"""
        <html>
          <body style="font-family: Arial, sans-serif; color: #1e293b; line-height: 1.5;">
            <div style="max-width: 600px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px;">
              <h2 style="margin-top: 0; color: #0f172a;">{action_label} Notification</h2>
              <p><strong>Employee:</strong> {emp_name} (ID: {emp_id})</p>
              <p><strong>Department:</strong> {dept}</p>
              <p><strong>Leave Type:</strong> {leave_type}</p>
              <p><strong>Dates:</strong> {start_d} to {end_d}</p>
              <p><strong>Handover To:</strong> {ho_name}</p>
              <p><strong>Reason:</strong> {reason}</p>
              <p><strong>Status:</strong> {status_str}</p>
              {approver_line}
              <hr style="border: none; border-top: 1px solid #e2e8f0; margin: 16px 0;" />
              <p style="font-size: 12px; color: #64748b;">Automated alert from Shanmuga HR Portal.</p>
            </div>
          </body>
        </html>
        """
        plain_text = (
            f"{action_label}\n"
            f"Employee: {emp_name} ({emp_id})\n"
            f"Department: {dept}\n"
            f"Leave Type: {leave_type}\n"
            f"Dates: {start_d} to {end_d}\n"
            f"Handover: {ho_name}\n"
            f"Reason: {reason}\n"
            f"Status: {status_str}\n"
        )

        _send_email_async(subject, plain_text, html_body, recipients, event_type=event_type, leave_obj=leave_obj)
        return len(recipients)
    except Exception as e:
        print("trigger_leave_email_alerts warning:", e)
        return 0


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def leave_email_alerts(request):
    """List all custom leave email alert rules or create a new rule."""
    try:
        col = _get_rules_collection()
        if request.method == 'GET':
            docs = list(col.find({}).sort("updated_at", -1))
            return Response([_serialize_rule(d) for d in docs], status=status.HTTP_200_OK)

        data = request.data
        name = str(data.get('name') or 'CEO Leave Alert').strip()
        emails = _parse_email_list(data.get('recipient_emails'))
        watched = [str(x).strip() for x in (data.get('watched_employee_ids') or []) if str(x).strip()]

        if not emails:
            return Response({"error": "Please provide at least one valid recipient email address."}, status=400)
        if not watched:
            return Response({"error": "Please select at least one employee."}, status=400)

        ctx = get_request_user_approval_context(request)
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        rule_id = f"rule-{uuid.uuid4().hex[:10]}"
        doc = {
            "rule_id": rule_id,
            "name": name,
            "enabled": bool(data.get("enabled", True)),
            "watched_employee_ids": list(dict.fromkeys(watched)),
            "recipient_emails": emails,
            "trigger_on_apply": bool(data.get("trigger_on_apply", False)),
            "trigger_on_approve": bool(data.get("trigger_on_approve", True)),
            "trigger_on_cancel": bool(data.get("trigger_on_cancel", False)),
            "updated_by": ctx.get('employee_id') or 'Admin',
            "updated_at": now_str,
        }
        col.insert_one(doc)
        return Response(_serialize_rule(doc), status=status.HTTP_201_CREATED)
    except Exception as e:
        return Response({"error": str(e)}, status=500)


@api_view(['PUT', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def leave_email_alert_detail(request, rule_id):
    """Update or delete a custom leave email alert rule."""
    try:
        col = _get_rules_collection()
        existing = col.find_one({"rule_id": rule_id})
        if not existing:
            return Response({"error": "Alert rule not found."}, status=404)

        if request.method == 'DELETE':
            col.delete_one({"rule_id": rule_id})
            return Response({"message": "Rule deleted."}, status=200)

        data = request.data
        emails = _parse_email_list(data.get('recipient_emails', existing.get('recipient_emails', [])))
        watched = [str(x).strip() for x in (data.get('watched_employee_ids', existing.get('watched_employee_ids', []))) if str(x).strip()]
        if not emails:
            return Response({"error": "At least one valid recipient email is required."}, status=400)
        if not watched:
            return Response({"error": "At least one employee must be selected."}, status=400)

        ctx = get_request_user_approval_context(request)
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        updates = {
            "name": str(data.get('name', existing.get('name', 'CEO Leave Alert'))).strip(),
            "enabled": bool(data.get("enabled", existing.get("enabled", True))),
            "watched_employee_ids": list(dict.fromkeys(watched)),
            "recipient_emails": emails,
            "trigger_on_apply": bool(data.get("trigger_on_apply", existing.get("trigger_on_apply", False))),
            "trigger_on_approve": bool(data.get("trigger_on_approve", existing.get("trigger_on_approve", True))),
            "trigger_on_cancel": bool(data.get("trigger_on_cancel", existing.get("trigger_on_cancel", False))),
            "updated_by": ctx.get('employee_id') or 'Admin',
            "updated_at": now_str,
        }
        col.update_one({"rule_id": rule_id}, {"$set": updates})
        existing.update(updates)
        return Response(_serialize_rule(existing), status=200)
    except Exception as e:
        return Response({"error": str(e)}, status=500)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def test_leave_email_alert(request):
    """Send a test email to verify SMTP delivery for configured recipients."""
    emails = _parse_email_list(request.data.get('recipient_emails'))
    if not emails:
        return Response({"error": "Please enter at least one valid email address to test."}, status=400)
    subj = "[Shanmuga HR] Test Leave Alert Email"
    try:
        send_mail(
            subject=subj,
            message="This is a test email from Shanmuga HR Leave Email Alert Settings.",
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@shanmugahospital.com"),
            recipient_list=emails,
            html_message="<p>This is a <strong>test notification</strong> from Shanmuga HR Leave Email Alert Settings.</p>",
            fail_silently=False,
        )
        _log_email_send("test", subj, emails, "Sent")
        return Response({"message": f"Test email sent successfully to {', '.join(emails)}."}, status=200)
    except Exception as e:
        _log_email_send("test", subj, emails, "Failed", str(e))
        return Response({"error": f"Failed to send test email: {str(e)}"}, status=500)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def leave_email_alert_logs(request):
    """Returns recent leave alert email delivery logs (latest 100)."""
    try:
        col = _get_email_logs_collection()
        docs = list(col.find({}, {'_id': 0}).sort("sent_at_ts", -1).limit(100))
        return Response(docs, status=200)
    except Exception as e:
        return Response({"error": str(e)}, status=500)
