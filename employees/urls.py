from django.urls import path
from . import views
from .views.analytics_and_reports import reports
from .views.attendance_management.shifts import (
    shift_list_create, shift_detail,
    department_list_create, department_detail,
    get_monthly_roster, assign_shift
)

from .views.mobile_app.notifications import (
    get_employee_notifications,
    mark_notifications_read,
    clear_notifications,
    get_unread_count,
    send_admin_notification,
    register_push_token,
    get_active_popup_announcement,
    get_attendance_push_status,
    toggle_attendance_push
)

from .views.mobile_app.config import (
    get_mobile_config,
    manage_mobile_settings
)






urlpatterns = [
    path('hrregistration/', views.registration),
    path('register/', views.register_employee, name='register-employee'),
    path('preview-face-frames/', views.preview_face_frames, name='preview-face-frames'),
    path('employees/', views.get_all_employees_with_images, name='employee-list'),
    path('employees/export-xls/', views.export_employees_xls, name='export-employees-xls'),
    path('employees/<str:employee_id>/', views.get_employee_detail, name='employee-detail'),
    path('register-device/', views.register_device_api, name='register-device'),
    path('employees_from_global/', views.get_all_employee_from_global, name='global-employees'),
    path('login/', views.login, name='login'),
    path('user-profile/<str:employee_id>/', views.get_user_profile, name='user-profile'),

    path("employees/<str:employee_id>/encode_face/", views.encode_employee_face),
    path('employees/<str:employee_id>/enable_face/', views.enable_facial_recognition),
    path('employees/<str:employee_id>/disable_face/', views.disable_facial_recognition),
    path('serve-file/<str:file_id>/', views.serve_file, name="serve_file"),
    path('serve_file/<str:file_id>/', views.serve_file, name="serve_file_underscore"),
    path('get_device_info/', views.get_device_info, name="serve_file"),
    path('employees/md5/<str:image_md5>/', views.get_employee_by_md5, name='get_employee_by_md5'),
    path('employees/image-by-md5/<str:image_md5>/', views.serve_employee_image_by_md5, name='serve_employee_image_by_md5'),
    path('mark/', views.mark_attendance, name='mark_attendance'),
    path('verify-face/', views.verify_face, name='verify_face'),
    path('hrregistration/', views.registration, name='registration'),
    path('login/', views.login, name='login'),
    path('attendance-report/', views.attendance_report_with_employee_details, name='attendance_report'),
    path('ip-login/', views.ip_login, name='ip-login'),
    path('my-ip/', views.my_ip, name='my-ip'),
    path('allowed-devices/', views.allowed_devices, name='allowed-devices'),
    path('allowed-devices/<int:device_id>/', views.allowed_devices, name='allowed-devices-detail'),
    path('global-departments/', views.get_global_departments, name='global-departments'),
    path('spoofing-reports/', views.get_spoofing_attempts, name='get_spoofing_attempts'),
    path('spoofing-reports/delete/', views.delete_spoofing_attempts, name='delete_spoofing_attempts'),
    
    # Manual Shift and Department URLs (Functional Views)
    path('shifts/', shift_list_create, name='shift-list'),
    path('shifts/<int:pk>/', shift_detail, name='shift-detail'),
    path('departments/', department_list_create, name='department-list'),
    path('departments/<int:pk>/', department_detail, name='department-detail'),

    # New Employee Features
    path('employee/today-status/', views.today_status, name='today_status'),
    path('employee/my-attendance/', views.my_attendance_report, name='my_attendance_report'),
    
    # Leave Management
    path('leaves/apply/', views.apply_leave, name='apply_leave'),
    path('leaves/my-leaves/', views.my_leaves, name='my_leaves'),
    path('leaves/pending/', views.pending_leaves, name='pending_leaves'),
    path('leaves/history/', views.leave_history, name='leave_history'),
    path('leaves/<int:leave_id>/status/', views.update_leave_status, name='update_leave_status'),
    path('leaves/handover-candidates/', views.handover_candidates, name='leave_handover_candidates'),
    path('leaves/handover-requests/', views.handover_requests, name='leave_handover_requests'),
    path('leaves/<int:leave_id>/handover-action/', views.handover_action, name='leave_handover_action'),
    path('leaves/<int:leave_id>/cancel/', views.cancel_leave, name='cancel_leave'),
    path('leaves/approved-for-revert/', views.approved_leaves_for_revert, name='approved_leaves_for_revert'),
    path('leaves/<int:leave_id>/revert/', views.revert_approved_leave, name='revert_approved_leave'),
    path('leaves/balances/', views.get_leave_balances, name='leave_balances'),
    path('employee/leave-balances/', views.get_leave_balances, name='employee_leave_balances'),
    path('leaves/policies/', views.leave_policies, name='leave_policies'),
    path('leaves/policies/<str:policy_id>/', views.leave_policy_detail, name='leave_policy_detail'),
    path('leaves/email-alerts/', views.leave_email_alerts, name='leave_email_alerts'),
    path('leaves/email-alerts/test/', views.test_leave_email_alert, name='test_leave_email_alert'),
    path('leaves/email-alerts/logs/', views.leave_email_alert_logs, name='leave_email_alert_logs'),
    path('leaves/email-alerts/<str:rule_id>/', views.leave_email_alert_detail, name='leave_email_alert_detail'),
    path('leaves/sync-balances/', views.sync_all_leave_balances, name='sync_all_leave_balances'),
    path('leave-types/', views.leave_type_list_create, name='leave-type-list'),
    path('leave-types/<int:pk>/', views.leave_type_detail, name='leave-type-detail'),


    # Roster URLs
    path('roster/', get_monthly_roster, name='get-monthly-roster'),
    path('roster/assign/', assign_shift, name='assign-shift'),
    path('roster/export/', views.export_roster_csv, name='export-roster-csv'),
    path('roster/export-xlsx/', views.export_roster_xlsx, name='export-roster-xlsx'),
    path('roster/import-xlsx/', views.import_roster_xlsx, name='import-roster-xlsx'),
    path('roster/preview-xlsx/', views.preview_roster_xlsx, name='preview-roster-xlsx'),
    path('roster/approve-data/', views.approve_roster_data, name='approve-roster-data'),
    
    path('roster-report/', reports.roster_attendance_report, name='roster-attendance-report'),

    # Canteen Token Endpoints
    path('canteen/issue-token/', views.issue_canteen_token, name='canteen-issue-token'),
    path('canteen/today-summary/', views.get_canteen_today_summary, name='canteen-today-summary'),
    path('canteen/history/', views.get_canteen_token_history, name='canteen-history'),
    path('canteen/rules/', views.manage_canteen_rules, name='canteen-rules'),

    # Employee Notifications
    path('employee/notifications/', get_employee_notifications, name='employee-notifications'),
    path('employee/notifications/mark-read/', mark_notifications_read, name='mark-notifications-read'),
    path('employee/notifications/clear/', clear_notifications, name='clear-notifications'),
    path('employee/notifications/unread-count/', get_unread_count, name='get-unread-count'),
    path('admin/send-notification/', send_admin_notification, name='admin-send-notification'),
    path('register-push-token/', register_push_token, name='register-push-token'),
    path('employee/notifications/active-popup/', get_active_popup_announcement, name='active-popup-announcement'),
    path('attendance-push/status/', get_attendance_push_status, name='attendance-push-status'),
    path('attendance-push/toggle/', toggle_attendance_push, name='attendance-push-toggle'),
    path('set-employee-password/', views.set_employee_password, name='set-employee-password'),
    path('set_employee_password/', views.set_employee_password, name='set_employee_password'),
    path('data-entitlements/', views.get_data_entitlements, name='data-entitlements'),
    path('get_data_departments/', views.get_data_departments, name='get-data-departments'),
    path('get_data_designation/', views.get_data_designation, name='get-data-designation'),
    path('getprimaryandadditionalrole/', views.getprimaryandadditionalrole, name='getprimaryandadditionalrole'),
    path('get_next_department_code/', views.get_next_department_code, name='get-next-department-code'),
    path('get_next_designation_code/', views.get_next_designation_code, name='get-next-designation-code'),
    path('addnew_department/', views.addnew_department, name='addnew-department'),
    path('addnew_designation/', views.addnew_designation, name='addnew-designation'),
    path('update_department/<str:dept_code>/', views.update_department, name='update-department'),
    path('update_designation/<str:desig_code>/', views.update_designation, name='update-designation'),
    path('get_data_organizations/', views.get_data_organizations, name='get-data-organizations'),
    path('addnew_organization/', views.addnew_organization, name='addnew-organization'),
    path('update_organization/<str:org_code>/', views.update_organization, name='update-organization'),
    path('bulk_assign_organization/', views.bulk_assign_organization, name='bulk-assign-organization'),
    path('employees_birthdays_today/', views.get_todays_birthdays, name='employees-birthdays-today'),
    path('employees_birthdays_monthly/', views.get_monthly_birthdays, name='employees-birthdays-monthly'),
    path('export_birthdays_csv/', views.export_birthdays_csv, name='export-birthdays-csv'),
    path('trigger_birthday_notifications/', views.trigger_birthday_notifications_api, name='trigger-birthday-notifications'),
    path('trigger-birthday-notifications/', views.trigger_birthday_notifications_api, name='trigger-birthday-notifications-dash'),
    path('send-birthday-wish/', views.send_birthday_wish_api, name='send-birthday-wish'),
    path('send_birthday_wish/', views.send_birthday_wish_api, name='send_birthday_wish'),
    path('check_employee_id/', views.check_employee_id, name='check-employee-id'),
    path('create_employee/', views.create_employee, name='create-employee'),

    path('update_employee/<str:employee_id>/', views.update_employee, name='update-employee'),
    path('UpdateUserStatus-user/<str:employee_id>/', views.update_user_status, name='update-user-status'),
    path('resend_employee_email/<str:employee_id>/', views.resend_employee_email, name='resend-employee-email'),
    path('get_employee_by_id/<str:employee_id>/', views.get_employee_by_id, name='get-employee-by-id'),
    path('get_employees_with_labels/', views.get_employees_with_labels, name='get-employees-with-labels'),
    path('upload-gridfs/', views.upload_file, name='upload-gridfs'),
    path('gridfs/<str:file_id>/', views.serve_file, name='serve-gridfs-file'),
    path('download-gridfs/<str:file_id>/', views.serve_file, name='download-gridfs-file'),
    path('approver-hierarchy/', views.get_approver_hierarchy, name='approver-hierarchy'),
    path('approver-hierarchy/staff/', views.get_approver_hierarchy_staff, name='approver-hierarchy-staff'),

    # HR Helpdesk & Support Tickets
    path('helpdesk/categories/', views.get_helpdesk_categories, name='helpdesk-categories'),
    path('helpdesk/tickets/', views.get_helpdesk_tickets, name='helpdesk-tickets'),
    path('helpdesk/tickets/create/', views.create_helpdesk_ticket, name='helpdesk-tickets-create'),
    path('helpdesk/tickets/<str:ticket_id>/update/', views.update_helpdesk_ticket, name='helpdesk-tickets-update'),

    # Mobile Full Profile, Photo & Change Password
    path('employee/full-profile/', views.get_full_employee_profile, name='employee-full-profile'),
    path('employee-profile-photo/<str:employee_id>/', views.serve_employee_profile_photo, name='employee-profile-photo'),
    path('change-password/', views.change_employee_password, name='change-employee-password'),

    # Mobile Self-Activation / Account Setup & Reset
    path('mobile-employee-check/', views.mobile_employee_check, name='mobile-employee-check'),
    path('mobile-create-login/', views.mobile_create_login, name='mobile-create-login'),
    path('mobile-reset-password/', views.mobile_reset_password, name='mobile-reset-password'),

    # Attendance 2-Tier Approvals (HOD -> Admin -> Gated Payroll)
    path('attendance/approval-summary/', views.get_attendance_approval_summary, name='attendance-approval-summary'),
    path('attendance/department-staff-summary/', views.get_department_staff_attendance_summary, name='attendance-department-staff-summary'),
    path('attendance/department-action/', views.department_attendance_action, name='attendance-department-action'),
    path('attendance/regularize-employee/', views.regularize_employee_attendance, name='attendance-regularize-employee'),

    # Payroll & Salary Management
    path('payroll/monthly/', views.monthly_payroll_view, name='monthly-payroll'),
    path('payroll/update-entry/', views.update_payroll_entry, name='update-payroll-entry'),
    path('payroll/approve/', views.approve_monthly_payroll, name='approve-monthly-payroll'),
    path('payroll/department-action/', views.department_payroll_action, name='department-payroll-action'),
    path('payroll/audit-trail/', views.payroll_audit_trail_view, name='payroll-audit-trail'),
    path('payroll/export-bank-sheet/', views.export_bank_transfer_sheet, name='export-bank-sheet'),
    path('payroll/export-pf-ecr/', views.export_pf_ecr, name='export-pf-ecr'),
    path('payroll/export-esi-return/', views.export_esi_return, name='export-esi-return'),
    path('payroll/export-csv/', views.export_payroll_csv, name='export-payroll-csv'),
    path('payroll/purge-drafts/', views.purge_draft_payrolls, name='purge-draft-payrolls'),
    path('payroll/payslip-pdf/<str:employee_id>/', views.download_payslip_html, name='download-payslip-html'),
    path('payroll/employee-payslips/<str:employee_id>/', views.employee_payslip_history, name='employee-payslip-history'),
    path('payroll/late-hours-deductions/', views.get_late_hours_deductions_report, name='payroll-late-hours-deductions'),
    path('payroll/late-hours-deductions/employee-events/', views.get_employee_late_events_breakdown, name='payroll-employee-late-events'),
    path('payroll/permissions/apply/', views.apply_employee_permission, name='payroll-apply-permission'),
    path('payroll/permissions/revoke/', views.revoke_employee_permission, name='payroll-revoke-permission'),
    path('payroll/permissions/employee-month/', views.get_employee_monthly_permissions, name='payroll-employee-permissions'),
    path('payroll/late-hours-deductions/manual-deduction/', views.manual_deduction_action, name='payroll-manual-deduction'),

    # Employee Permission Requests & Approvals (Web + Mobile)
    path('permissions/apply/', views.submit_permission_request, name='permission-apply'),
    path('permissions/my-requests/', views.get_my_permission_requests, name='permission-my-requests'),
    path('permissions/pending/', views.get_pending_permission_requests, name='permission-pending'),
    path('permissions/review/', views.review_permission_request, name='permission-review'),
    path('permissions/approved-for-revert/', views.approved_permissions_for_revert, name='permission-approved-for-revert'),
    path('permissions/revert/', views.revert_approved_permission, name='permission-revert'),
    path('mobile/permissions/apply/', views.submit_permission_request, name='mobile-permission-apply'),
    path('mobile/permissions/my-requests/', views.get_my_permission_requests, name='mobile-my-permissions'),
    path('mobile/permissions/pending/', views.get_pending_permission_requests, name='mobile-pending-permissions'),
    path('mobile/permissions/review/', views.review_permission_request, name='mobile-review-permission'),

    # Mobile App Remote Configuration & Admin Settings
    path('mobile/config/', get_mobile_config, name='mobile-config'),
    path('admin/mobile-settings/', manage_mobile_settings, name='admin-mobile-settings'),
]





