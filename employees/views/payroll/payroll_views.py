import os
import io
import re
import csv
import json
import logging
import calendar
from datetime import datetime, date, time, timedelta
from bson import ObjectId
import pytz
from django.http import HttpResponse, JsonResponse
from rest_framework.decorators import api_view, permission_classes
from employees.permissions import HasRoleAndDataPermission
from rest_framework.response import Response
from rest_framework import status
from pymongo import MongoClient

logger = logging.getLogger(__name__)
IST = pytz.timezone('Asia/Kolkata')

def to_ist(dt):
    if not dt:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except:
            return None
    if dt.tzinfo is None:
        dt = pytz.UTC.localize(dt)
    return dt.astimezone(IST)

def get_mongo_db():
    from employees.views.common.utils import get_mongo_client
    client = get_mongo_client()
    db_name = os.environ.get('GLOBAL_DB_NAME', 'Global')
    if client:
        return client[db_name]
    mongo_uri = os.environ.get('GLOBAL_DB_HOST', 'mongodb://admin:SMRFT%40prod2026@45.252.190.162:27017/')
    client = MongoClient(mongo_uri)
    return client[db_name]


def calculate_late_hours_lop(late_minutes_list):
    """
    Implements the August 2026 Late Hours New Formula:
    1. 0 to 10 mins: Free grace period (0 penalty).
    2. 11 to 30 mins: Occasions rule.
       - 0 to 3 occasions: 0 LOP
       - 4 to 5 occasions: 0.5 LOP
       - 6 to 8 occasions: 1.0 LOP
       - 9 to 11 occasions: 1.5 LOP
       - 12 to 14 occasions: 2.0 LOP
       - 15 to 17 occasions: 2.5 LOP
       - 18 to 20 occasions: 3.0 LOP
       - 21 to 23 occasions: 3.5 LOP
       - 24+ occasions: 4.0 LOP
    3. Heavy late hours:
       - 31 to 60 mins (0.5 to 1 hr): 0.5 Day LOP per occurrence
       - Above 60 mins (> 1 hr): 1.0 Day LOP per occurrence
    Returns dict with breakdown and total late LOP days.
    """
    occ_count = sum(1 for m in late_minutes_list if 10 < m <= 30)
    
    occ_slabs = [
        (24, 4.0), (21, 3.5), (18, 3.0), (15, 2.5),
        (12, 2.0), (9, 1.5), (6, 1.0), (4, 0.5), (0, 0.0)
    ]
    occ_lop = 0.0
    for threshold, lop in occ_slabs:
        if occ_count >= threshold:
            occ_lop = lop
            break
            
    heavy_half = sum(1 for m in late_minutes_list if 30 < m <= 60)
    heavy_full = sum(1 for m in late_minutes_list if m > 60)
    heavy_lop = (heavy_half * 0.5) + (heavy_full * 1.0)
    
    total_late_lop = round(occ_lop + heavy_lop, 2)
    return {
        'occ_count': occ_count,
        'occ_lop': occ_lop,
        'heavy_half_count': heavy_half,
        'heavy_full_count': heavy_full,
        'heavy_lop': heavy_lop,
        'total_late_lop_days': total_late_lop
    }


def calculate_attendance_metrics_from_roster(target_month=None, employee_ids=None, treat_sp_as_present=True, from_date=None, to_date=None):
    """
    Computes exact Present Days, LOP (Absent) Days, and Single Punch (SP) Days
    matching the Duty Roster Attendance Report for a target month or custom date range.
    Only true unapproved missed shifts count as LOP.
    Leaves (EL, CL, SL, etc.) and Week Offs/Holidays/Sundays count as Paid days (Present).
    """
    if from_date and to_date:
        if isinstance(from_date, str):
            start_date = datetime.strptime(str(from_date).strip(), '%Y-%m-%d').date()
        elif isinstance(from_date, datetime):
            start_date = from_date.date()
        else:
            start_date = from_date

        if isinstance(to_date, str):
            end_date = datetime.strptime(str(to_date).strip(), '%Y-%m-%d').date()
        elif isinstance(to_date, datetime):
            end_date = to_date.date()
        else:
            end_date = to_date
        target_month = f"{start_date.year:04d}-{start_date.month:02d}"
    else:
        try:
            parts = str(target_month).split('-')
            year = int(parts[0])
            month = int(parts[1])
        except Exception:
            now = datetime.now()
            year = now.year
            month = now.month
            target_month = f"{year:04d}-{month:02d}"

        _, last_day = calendar.monthrange(year, month)
        start_date = date(year, month, 1)
        end_date = date(year, month, last_day)

    report_dates = []
    curr = start_date
    while curr <= end_date:
        report_dates.append(curr)
        curr += timedelta(days=1)

    total_days_in_month = len(report_dates)

    db = get_mongo_db()

    # 1. Fetch All Shifts & Shift Schedules from MongoDB Global directly
    from employees.models import Shift, LeaveRequest
    all_shifts = {s.id: s for s in Shift.objects.all()}

    start_dt_sch = datetime.combine(start_date, datetime.min.time())
    end_dt_sch = datetime.combine(end_date, datetime.max.time())
    sch_query = {
        'date': {'$gte': start_dt_sch, '$lte': end_dt_sch}
    }
    if employee_ids:
        sch_query['employee_id'] = {'$in': [str(eid) for eid in employee_ids]}

    schedules_raw = list(db['employees_employeeshiftschedule'].find(
        sch_query, 
        {'_id': 0, 'employee_id': 1, 'shift_id': 1, 'date': 1}
    ))
    schedule_map = {}
    for sch in schedules_raw:
        sch_date = sch['date'].date() if isinstance(sch.get('date'), datetime) else sch.get('date')
        schedule_map[(str(sch.get('employee_id', '')), sch_date)] = all_shifts.get(sch.get('shift_id'))

    # 2. Fetch Attendance Punches from MongoDB Global directly
    start_dt = datetime.combine(start_date - timedelta(days=1), datetime.min.time())
    end_dt = datetime.combine(end_date + timedelta(days=1), datetime.max.time())

    att_query = {
        'attendence_time': {'$gte': start_dt, '$lte': end_dt}
    }
    if employee_ids:
        att_query['employee_id'] = {'$in': [str(eid) for eid in employee_ids]}

    attendance_records = list(db['employees_employeeattendance'].find(
        att_query,
        {'_id': 0, 'employee_id': 1, 'attendence_time': 1, 'attendence_type': 1}
    ).sort([('employee_id', 1), ('attendence_time', 1)]))

    # Process attendance into date-assigned punches matching Roster Report
    attendance_map = {}
    current_emp_id = None
    current_shift_date = None
    last_in_time = None
    noon_time = time(12, 0)

    for att in attendance_records:
        att_time = att.get('attendence_time')
        if not att_time:
            continue
        ist_time = to_ist(att_time)
        if not ist_time:
            continue
        punch_date = ist_time.date()
        
        eid = str(att.get('employee_id', ''))
        if current_emp_id != eid:
            current_emp_id = eid
            current_shift_date = None
            last_in_time = None
            
        punch_type = att.get('attendence_type')
        assigned_date = punch_date
        
        if punch_type == 'IN':
            current_shift_date = punch_date
            last_in_time = ist_time
            assigned_date = current_shift_date
        elif punch_type == 'OUT':
            if current_shift_date and last_in_time:
                if (ist_time - last_in_time).total_seconds() <= 16 * 3600:
                    assigned_date = current_shift_date
                else:
                    if ist_time.time() < noon_time:
                        assigned_date = punch_date - timedelta(days=1)
            else:
                if ist_time.time() < noon_time:
                    assigned_date = punch_date - timedelta(days=1)

        key = (eid, assigned_date)
        if key not in attendance_map:
            attendance_map[key] = []
        attendance_map[key].append({'time': ist_time, 'type': punch_type})

    # 3. Fetch Approved Leaves
    approved_leave_map = {}
    try:
        leaves = LeaveRequest.objects.filter(
            status='Approved',
            start_date__lte=end_date,
            end_date__gte=start_date
        )
        for l in leaves:
            eid = str(l.employee_id)
            c = max(l.start_date, start_date)
            e = min(l.end_date, end_date)
            while c <= e:
                approved_leave_map[(eid, c)] = l.leave_type or 'Leave'
                c += timedelta(days=1)
    except Exception as e:
        logger.warning(f"Error querying leaves for payroll: {e}")

    # 3b. Fetch granted/approved permissions from backend_diagnostics_permissions
    permissions_map = {}
    try:
        perm_col = db['backend_diagnostics_permissions']
        date_strs = [d.strftime('%Y-%m-%d') for d in report_dates]
        perm_query = {
            'date': {'$in': date_strs},
            '$or': [{'status': 'Approved'}, {'status': {'$exists': False}}, {'status': None}, {'status': ''}]
        }
        if employee_ids:
            perm_query['employeeId'] = {'$in': [str(eid) for eid in employee_ids]}
        for p in perm_col.find(perm_query):
            permissions_map[(str(p.get('employeeId', '')), str(p.get('date', '')))] = p
    except Exception as e:
        logger.warning(f"Error querying permissions for payroll: {e}")

    # 4. Evaluate each employee per day
    all_emp_ids = set()
    if employee_ids:
        all_emp_ids.update([str(e) for e in employee_ids])
    for (eid, _) in schedule_map.keys():
        all_emp_ids.add(eid)
    for (eid, _) in attendance_map.keys():
        all_emp_ids.add(eid)

    metrics = {}

    for eid in all_emp_ids:
        present_count = 0.0
        lop_count = 0.0
        off_count = 0
        leave_count = 0
        sp_count = 0
        sp_dates = []
        daily_records = []
        late_minutes_list = []
        late_events_list = []

        for current_date in report_dates:
            shift_obj = schedule_map.get((eid, current_date))
            punches = attendance_map.get((eid, current_date), [])
            is_approved_leave = (eid, current_date) in approved_leave_map

            shift_name = shift_obj.name.upper() if shift_obj else ""
            is_leave_shift = False
            if shift_obj:
                is_leave_shift = (
                    (shift_obj.start_time.strftime('%H:%M') == '00:00' and shift_obj.end_time.strftime('%H:%M') == '00:00')
                    or shift_name in ['OFF', 'EL', 'CL', 'SL', 'ML', 'COFF', 'LEAVE', 'WEEK OFF', 'PH', 'COL', 'PL', 'OD']
                )

            in_punches = [p for p in punches if p.get('type') == 'IN']
            out_punches = [p for p in punches if p.get('type') == 'OUT']
            day_shortfall_mins = 0
            day_shortfall_str = '-'

            # Calculate Roster Time Shortfall (Expected Shift Duration vs Actual Worked Hours)
            if in_punches and out_punches and shift_obj and not is_leave_shift:
                first_in = min([p['time'] for p in in_punches])
                last_out = max([p['time'] for p in out_punches])
                if last_out > first_in:
                    act_mins = int((last_out - first_in).total_seconds() // 60)
                    st = shift_obj.start_time
                    et = shift_obj.end_time
                    st_mins = st.hour * 60 + st.minute
                    et_mins = et.hour * 60 + et.minute
                    if et_mins < st_mins:
                        et_mins += 24 * 60  # Overnight shift
                    exp_mins = et_mins - st_mins
                    shortfall = exp_mins - act_mins

                    # Check for granted 1-hour permission on this date
                    date_str = current_date.strftime('%Y-%m-%d')
                    perm_doc = permissions_map.get((eid, date_str))
                    perm_mins = int(perm_doc.get('durationMins') or perm_doc.get('duration_mins') or 60) if perm_doc else 0
                    effective_shortfall = max(0, shortfall - perm_mins)
                    grace_period = 10

                    if effective_shortfall > grace_period:
                        net_shortfall = effective_shortfall - grace_period
                        if net_shortfall > 0:
                            day_shortfall_mins = net_shortfall
                            day_shortfall_str = f"{net_shortfall // 60}h {net_shortfall % 60:02d}m" if net_shortfall >= 60 else f"{net_shortfall}m"
                            # Pass effective_shortfall (not net_shortfall) so calculate_late_hours_lop does not subtract the 10m grace period twice
                            late_minutes_list.append(effective_shortfall)
                            penalty_label = (
                                'Heavy Delay (1.0 Day LOP)' if effective_shortfall > 60
                                else ('Heavy Delay (0.5 Day LOP)' if effective_shortfall > 30 else 'Occasion Shortfall')
                            )
                            late_events_list.append({
                                'date': date_str,
                                'day_name': current_date.strftime('%a'),
                                'shift_name': shift_name,
                                'shift_timing': f"{st.strftime('%H:%M')} - {et.strftime('%H:%M')}",
                                'expected_mins': exp_mins,
                                'expected_hours_str': f"{exp_mins // 60}h {exp_mins % 60:02d}m",
                                'actual_mins': act_mins,
                                'actual_hours_str': f"{act_mins // 60}h {act_mins % 60:02d}m",
                                'check_in': first_in.strftime('%H:%M:%S'),
                                'check_out': last_out.strftime('%H:%M:%S'),
                                'raw_shortfall_mins': shortfall,
                                'permission_mins': perm_mins,
                                'permission_applied': bool(perm_doc),
                                'permission_reason': perm_doc.get('reason') if perm_doc else '',
                                'permission_approved_by': perm_doc.get('approvedBy') if perm_doc else '',
                                'effective_shortfall_mins': effective_shortfall,
                                'grace_mins': grace_period,
                                'net_shortfall_mins': net_shortfall,
                                'shortfall_str': day_shortfall_str,
                                'is_heavy': effective_shortfall > 30,
                                'penalty_type': penalty_label
                            })
                    elif perm_doc and shortfall > 0:
                        # Shortfall was fully waived by permission!
                        day_shortfall_str = 'Waived by 1h Permission'
                        late_events_list.append({
                            'date': date_str,
                            'day_name': current_date.strftime('%a'),
                            'shift_name': shift_name,
                            'shift_timing': f"{st.strftime('%H:%M')} - {et.strftime('%H:%M')}",
                            'expected_mins': exp_mins,
                            'expected_hours_str': f"{exp_mins // 60}h {exp_mins % 60:02d}m",
                            'actual_mins': act_mins,
                            'actual_hours_str': f"{act_mins // 60}h {act_mins % 60:02d}m",
                            'check_in': first_in.strftime('%H:%M:%S'),
                            'check_out': last_out.strftime('%H:%M:%S'),
                            'raw_shortfall_mins': shortfall,
                            'permission_mins': perm_mins,
                            'permission_applied': True,
                            'permission_reason': perm_doc.get('reason', ''),
                            'permission_approved_by': perm_doc.get('approvedBy', ''),
                            'effective_shortfall_mins': 0,
                            'grace_mins': grace_period,
                            'net_shortfall_mins': 0,
                            'shortfall_str': day_shortfall_str,
                            'is_heavy': False,
                            'penalty_type': 'Waived by 1h Permission'
                        })
                    elif shortfall > 0 and effective_shortfall <= grace_period:
                        day_shortfall_str = f"Within Grace ({shortfall}m)"

            first_in = min([p['time'] for p in in_punches]) if in_punches else None
            last_out = max([p['time'] for p in out_punches]) if out_punches else None
            is_sp_day = False

            if current_date > date.today():
                # Future date in the current month: not an absent day!
                off_count += 1
                present_count += 1
                day_status = 'Future'
                status_code = '-'
            elif in_punches and out_punches:
                # Both IN and OUT punches -> Full Present
                present_count += 1
                day_status = 'Present'
                status_code = 'P'
            elif in_punches or out_punches:
                # Single punch
                sp_count += 1
                is_sp_day = True
                sp_dates.append(current_date.strftime('%Y-%m-%d'))
                if treat_sp_as_present:
                    present_count += 1
                else:
                    present_count += 0.5
                    lop_count += 0.5
                day_status = 'Single Punch'
                status_code = 'SP'
            elif is_approved_leave or is_leave_shift:
                # Approved leave shift or formal leave -> Paid day (0 LOP)
                leave_count += 1
                present_count += 1
                day_status = approved_leave_map.get((eid, current_date), shift_name or 'Leave')
                status_code = 'L'
            elif not shift_obj or current_date.weekday() == 6:
                # Week Off / Sunday / Unassigned -> Paid day (0 LOP)
                off_count += 1
                present_count += 1
                day_status = 'Week Off'
                status_code = 'WO'
            else:
                # Past/today shift was assigned, but employee has no punches and no approved leave -> True Absent / LOP
                lop_count += 1
                day_status = 'Absent'
                status_code = 'A'

            daily_records.append({
                'date': current_date.strftime('%Y-%m-%d'),
                'day': current_date.strftime('%a'),
                'shift_name': shift_name or ('Week Off' if current_date.weekday() == 6 else 'General'),
                'shift_timing': f"{shift_obj.start_time.strftime('%H:%M')} - {shift_obj.end_time.strftime('%H:%M')}" if shift_obj else '-',
                'check_in': first_in.strftime('%H:%M:%S') if first_in else '-',
                'check_out': last_out.strftime('%H:%M:%S') if last_out else '-',
                'status': day_status,
                'status_code': status_code,
                'is_single_punch': is_sp_day,
                'is_absent': status_code == 'A',
                'shortfall_minutes': day_shortfall_mins,
                'shortfall_str': day_shortfall_str
            })

        late_lop_info = calculate_late_hours_lop(late_minutes_list)
        tot_sf_mins = sum(late_minutes_list)
        sf_hours_str = f"{tot_sf_mins // 60}h {tot_sf_mins % 60:02d}m" if tot_sf_mins >= 60 else (f"{tot_sf_mins}m" if tot_sf_mins > 0 else "0m")

        metrics[eid] = {
            'total_month_days': total_days_in_month,
            'present_days': present_count,
            'lop_days': lop_count,
            'sp_days': sp_count,
            'sp_dates': sp_dates,
            'off_days': off_count,
            'leave_days': leave_count,
            'total_shortfall_mins': tot_sf_mins,
            'shortfall_hours_str': sf_hours_str,
            'daily_records': daily_records,
            'late_minutes_list': late_minutes_list,
            'late_events_list': late_events_list,
            'late_lop_days': late_lop_info['total_late_lop_days'],
            'late_lop_info': late_lop_info
        }

    return metrics, total_days_in_month


def parse_payroll_num(val, default=0.0):
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(',', '')
    if not s:
        return default
    try:
        return float(s)
    except Exception:
        return default


def compute_salary_components(profile):
    """
    Single source of truth for employee joining/fixed salary setup
    from profile['salaryDetails'] (matching the Green Excel columns).
    """
    salary_info = (profile or {}).get('salaryDetails', {}) or {}
    basic = parse_payroll_num(salary_info.get('basicSalary'))
    hra = parse_payroll_num(salary_info.get('hra'), 0.0)
    allowances = parse_payroll_num(
        salary_info.get('allowances') if salary_info.get('allowances') is not None else salary_info.get('otherAllowances'),
        0.0
    )
    sum_components = round(basic + hra + allowances, 2)
    fixed_gross = sum_components if sum_components > 0 else parse_payroll_num(salary_info.get('grossSalary'))

    pf_applicable = bool(salary_info.get('pfApplicable', False))
    if pf_applicable:
        fixed_pf_wage = parse_payroll_num(salary_info.get('fixedPfWage'))
        if fixed_pf_wage == 0.0 and basic > 0:
            fixed_pf_wage = min(basic, 25000.0)
    else:
        fixed_pf_wage = 0.0

    # ESI Eligibility based on Basic & DA <= 21,000 (unless explicitly overridden)
    if 'esiApplicable' in salary_info and salary_info.get('esiApplicable') is not None:
        esi_applicable = bool(salary_info.get('esiApplicable'))
    else:
        esi_applicable = (basic > 0 and basic <= 21000.0)

    if esi_applicable:
        fixed_esi_wage = parse_payroll_num(salary_info.get('fixedEsiWage'))
        if fixed_esi_wage == 0.0 and basic > 0:
            fixed_esi_wage = basic
    else:
        fixed_esi_wage = 0.0

    raw_pt = salary_info.get('professionalTax')
    pt_val = parse_payroll_num(raw_pt, 208.0) if (raw_pt is not None and str(raw_pt).strip() != '') else 208.0
    tds_val = parse_payroll_num(salary_info.get('tds') if salary_info.get('tds') is not None else salary_info.get('tdsDeduction'), 0.0)
    hostel_applicable = bool(salary_info.get('hostelApplicable', False))

    pf_ee_fixed = float(round(fixed_pf_wage * 0.12)) if pf_applicable else 0.0
    esi_ee_fixed = float(round(fixed_esi_wage * 0.0075)) if esi_applicable else 0.0

    return {
        'basicSalary': round(basic, 2),
        'hra': round(hra, 2),
        'allowances': round(allowances, 2),
        'grossSalary': round(fixed_gross, 2),
        'pfApplicable': pf_applicable,
        'fixedPfWage': round(fixed_pf_wage, 2),
        'pf': pf_ee_fixed,
        'pfEmployer': pf_ee_fixed,
        'esiApplicable': esi_applicable,
        'fixedEsiWage': round(fixed_esi_wage, 2),
        'esi': esi_ee_fixed,
        'esiEmployer': float(round(fixed_esi_wage * 0.0325)) if esi_applicable else 0.0,
        'professionalTax': round(pt_val, 2),
        'tdsDeduction': round(tds_val, 2),
        'hostelApplicable': hostel_applicable,
    }


def recalculate_payroll_totals(doc):
    """
    Single source of truth for variable allowances, fixed deductions, variable deductions,
    totalDeductions, and netSalary on any payroll document:
      Net Salary = Earned Gross + Total Variable Allowance - Total Fixed Deductions - Total Variable Deductions
    """
    earned_gross = parse_payroll_num(
        doc.get('earnedGrossSalary') if doc.get('earnedGrossSalary') is not None else doc.get('grossSalary')
    )
    ot = parse_payroll_num(doc.get('overtimeAllowance'))
    special = parse_payroll_num(doc.get('specialAllowance'))
    incentives = parse_payroll_num(doc.get('incentives'))
    arrear = parse_payroll_num(doc.get('arrear'))
    cl_encash = parse_payroll_num(doc.get('clEncashment'))
    tot_var_allow = round(ot + special + incentives + arrear + cl_encash, 2)

    pf = parse_payroll_num(doc.get('pf') if doc.get('pf') is not None else doc.get('pfDeduction'))
    esi = parse_payroll_num(doc.get('esi') if doc.get('esi') is not None else doc.get('esiDeduction'))
    pt = parse_payroll_num(doc.get('professionalTax'))
    tot_fixed_ded = round(pf + esi + pt, 2)

    locker = parse_payroll_num(doc.get('lockerKeyDeposit'))
    uniform = parse_payroll_num(doc.get('uniformId'))
    id_card = parse_payroll_num(doc.get('idCardDeduction'))
    mess_eb = parse_payroll_num(doc.get('messEb'))
    other_ded = parse_payroll_num(doc.get('otherDeductions'))
    tds = parse_payroll_num(doc.get('tdsDeduction'))
    caution = parse_payroll_num(doc.get('cautionDeposit'))
    vaccine = parse_payroll_num(doc.get('vaccineDeduction'))
    fines = parse_payroll_num(doc.get('fines'))
    manual_ded = parse_payroll_num(doc.get('manualDeduction'))
    tot_var_ded = round(locker + uniform + id_card + mess_eb + other_ded + tds + caution + vaccine + fines + manual_ded, 2)

    tot_ded = round(tot_fixed_ded + tot_var_ded, 2)
    net = max(0.0, round(earned_gross + tot_var_allow - tot_ded, 2))
    doc['totalVariableAllowance'] = tot_var_allow
    doc['totalFixedDeductions'] = tot_fixed_ded
    doc['totalVariableDeductions'] = tot_var_ded
    doc['totalDeductions'] = tot_ded
    doc['netSalary'] = net
    return tot_ded, net


def build_employee_payroll_doc(
    profile,
    att_metric,
    reg_doc,
    existing_doc,
    target_month,
    from_date_str,
    to_date_str,
    period_key,
    total_month_days,
    clean_dept,
    s_no=0,
    now_ts=None,
    preserve_manual_late=False,
):
    """
    Unified builder for a monthly payroll document using actual cycle days (28/30/31)
    for pro-rata Earned Gross, Earned PF Wage, and Earned ESI Wage.
    """
    now_ts = now_ts or datetime.utcnow()
    emp_id = str(profile.get('employeeId', '')).strip()
    bank_info = profile.get('bankDetails', {}) or {}
    sal = compute_salary_components(profile)

    basic = sal['basicSalary']
    hra = sal['hra']
    allowances = sal['allowances']
    fixed_gross = sal['grossSalary']
    pf_applicable = sal['pfApplicable']
    fixed_pf_wage = sal['fixedPfWage']
    esi_applicable = sal['esiApplicable']
    fixed_esi_wage = sal['fixedEsiWage']
    hostel_applicable = sal['hostelApplicable']

    att_metric = att_metric or {
        'present_days': 0,
        'lop_days': 0.0,
        'sp_days': 0,
        'late_lop_days': 0.0,
        'late_lop_info': {},
        'late_events_list': [],
    }

    if reg_doc:
        present_days = float(reg_doc.get('regularizedPresentDays', att_metric.get('present_days', 0)) or 0)
        absent_lop_days = float(reg_doc.get('regularizedLopDays', att_metric.get('lop_days', 0.0)) or 0)
        sp_days = int(reg_doc.get('regularizedSpDays', att_metric.get('sp_days', 0)) or 0)
        is_reg = True
        reg_reason = reg_doc.get('reason', '')
    else:
        present_days = float(att_metric.get('present_days', 0) or 0)
        absent_lop_days = float(att_metric.get('lop_days', 0.0) or 0)
        sp_days = int(att_metric.get('sp_days', 0) or 0)
        is_reg = False
        reg_reason = ''

    late_lop_days = float(att_metric.get('late_lop_days', 0.0) or 0)
    total_lop_days = round(absent_lop_days + late_lop_days, 2)

    divisor = float(total_month_days) if total_month_days > 0 else 30.0
    total_pay_days = max(0.0, round(divisor - absent_lop_days - late_lop_days, 2))
    if reg_doc:
        total_pay_days = max(0.0, round(present_days - late_lop_days, 2))

    # Pro-rata Earned Gross, PF Wage, and ESI Wage using actual cycle days (28/30/31)
    earned_gross = round((fixed_gross / divisor) * total_pay_days, 2) if fixed_gross > 0 else 0.0
    earned_pf_wage = round((fixed_pf_wage / divisor) * total_pay_days, 2) if (pf_applicable and fixed_pf_wage > 0) else 0.0
    earned_esi_wage = round((fixed_esi_wage / divisor) * total_pay_days, 2) if (esi_applicable and fixed_esi_wage > 0) else 0.0

    pf_ee = float(round(earned_pf_wage * 0.12)) if pf_applicable else 0.0
    pf_er = float(round(fixed_pf_wage * 0.12)) if pf_applicable else 0.0
    esi_ee = float(round(earned_esi_wage * 0.0075)) if esi_applicable else 0.0
    esi_er = float(round(fixed_esi_wage * 0.0325)) if esi_applicable else 0.0

    daily_gross = (fixed_gross / divisor) if fixed_gross > 0 else 0.0
    absent_lop_ded = round(daily_gross * absent_lop_days, 2) if absent_lop_days > 0 else 0.0
    auto_late_ded = round(daily_gross * late_lop_days, 2) if late_lop_days > 0 else 0.0

    ex = existing_doc or {}
    cl_encash = parse_payroll_num(ex.get('clEncashment'))
    incentives = parse_payroll_num(ex.get('incentives'))
    ot_allow = parse_payroll_num(ex.get('overtimeAllowance'))
    spec_allow = parse_payroll_num(ex.get('specialAllowance'))
    arrear = parse_payroll_num(ex.get('arrear'))
    late_ded = parse_payroll_num(ex.get('lateDeduction'), auto_late_ded) if preserve_manual_late else auto_late_ded

    pt_val = parse_payroll_num(ex.get('professionalTax'), sal['professionalTax']) if ex.get('professionalTax') is not None else sal['professionalTax']
    default_mess = 2500.0 if hostel_applicable else 0.0
    mess_val = parse_payroll_num(ex.get('messEb'), default_mess) if ex.get('messEb') is not None else default_mess

    pay_doc = {
        's_no': s_no,
        'month': target_month,
        'fromDate': from_date_str,
        'toDate': to_date_str,
        'periodKey': period_key,
        'employeeId': emp_id,
        'employeeName': profile.get('employeeName') or profile.get('name') or profile.get('employee_name') or f"Employee {emp_id}",
        'department': clean_dept,
        'designation': profile.get('designation', 'Employee'),
        'organizationUnit': profile.get('organizationUnit') or 'Shanmuga Hospital',
        'organizationCode': profile.get('organizationCode') or 'ORG001',
        'paymentMode': ex.get('paymentMode') or bank_info.get('paymentMode', 'Bank Transfer'),
        'bankName': bank_info.get('bankName', ''),
        'accountNumber': bank_info.get('accountNumber', ''),
        'ifscCode': bank_info.get('ifscCode', ''),
        'panNumber': bank_info.get('panNumber', ''),

        # Attendance & Pay Days
        'totalMonthDays': total_month_days,
        'presentDays': round(present_days, 1),
        'totalPayDays': total_pay_days,
        'lopDays': total_lop_days,
        'absentLopDays': round(absent_lop_days, 2),
        'lateLopDays': round(late_lop_days, 2),
        'lateLopInfo': att_metric.get('late_lop_info', {}),
        'lateEventsList': att_metric.get('late_events_list', []),
        'spDays': sp_days,
        'isRegularized': is_reg,
        'regularizationReason': reg_reason,

        # Fixed & Earned Earnings
        'basicSalary': basic,
        'hra': hra,
        'allowances': allowances,
        'grossSalary': fixed_gross,
        'earnedGrossSalary': earned_gross,

        # Variable Allowances
        'overtimeAllowance': ot_allow,
        'specialAllowance': spec_allow,
        'incentives': incentives,
        'arrear': arrear,
        'clEncashment': cl_encash,

        # PF & ESI (Pro-Rata EE, Fixed ER)
        'pfApplicable': pf_applicable,
        'fixedPfWage': fixed_pf_wage,
        'earnedPfWage': earned_pf_wage,
        'pf': pf_ee,
        'pfEmployer': pf_er,
        'esiApplicable': esi_applicable,
        'fixedEsiWage': fixed_esi_wage,
        'earnedEsiWage': earned_esi_wage,
        'esi': esi_ee,
        'esiEmployer': esi_er,
        'professionalTax': pt_val,

        # LOP & Variable Deductions
        'lopDeduction': absent_lop_ded,
        'lateDeduction': late_ded,
        'lockerKeyDeposit': parse_payroll_num(ex.get('lockerKeyDeposit')),
        'uniformId': parse_payroll_num(ex.get('uniformId')),
        'idCardDeduction': parse_payroll_num(ex.get('idCardDeduction')),
        'hostelApplicable': hostel_applicable,
        'messEb': mess_val,
        'tdsDeduction': parse_payroll_num(ex.get('tdsDeduction'), sal['tdsDeduction']),
        'cautionDeposit': parse_payroll_num(ex.get('cautionDeposit')),
        'vaccineDeduction': parse_payroll_num(ex.get('vaccineDeduction')),
        'fines': parse_payroll_num(ex.get('fines')),
        'fineRemarks': ex.get('fineRemarks', ''),
        'otherDeductions': parse_payroll_num(ex.get('otherDeductions')),
        'otherDeductionsRemarks': ex.get('otherDeductionsRemarks', ''),
        'manualDeduction': parse_payroll_num(ex.get('manualDeduction')),
        'manualDeductionType': ex.get('manualDeductionType', ''),
        'manualDeductionReason': ex.get('manualDeductionReason', ''),

        'status': ex.get('status', 'Draft'),
        'departmentStatus': ex.get('departmentStatus', 'Draft'),
        'hasHodEdits': ex.get('hasHodEdits', False),
        'auditTrail': ex.get('auditTrail', []),
        'hodApprovedBy': ex.get('hodApprovedBy'),
        'hodApprovedAt': ex.get('hodApprovedAt'),
        'adminApprovedBy': ex.get('adminApprovedBy'),
        'adminApprovedAt': ex.get('adminApprovedAt'),
        'created_at': ex.get('created_at', now_ts),
        'updated_at': now_ts,
    }
    recalculate_payroll_totals(pay_doc)
    return pay_doc


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def monthly_payroll_view(request):
    """
    GET: Retrieve payroll for a specific month or date range (?fromDate=YYYY-MM-DD&toDate=YYYY-MM-DD or ?month=YYYY-MM).
    POST: Generate / Regenerate payroll draft with Duty Roster attendance matching for the specified date range.
    """
    try:
        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        profiles_col = db['backend_diagnostics_profile']
        
        from_date_in = request.GET.get('fromDate') or request.GET.get('from_date') or request.data.get('fromDate') or request.data.get('from_date')
        to_date_in = request.GET.get('toDate') or request.GET.get('to_date') or request.data.get('toDate') or request.data.get('to_date')
        target_month = request.GET.get('month') or request.data.get('month')

        if from_date_in and to_date_in:
            from_date_str = str(from_date_in).strip()
            to_date_str = str(to_date_in).strip()
            if not target_month:
                target_month = to_date_str[:7]
            period_key = f"{from_date_str}_{to_date_str}"
        else:
            if not target_month:
                target_month = datetime.now().strftime('%Y-%m')
            try:
                parts = target_month.split('-')
                y, m = int(parts[0]), int(parts[1])
            except:
                now = datetime.now()
                y, m = now.year, now.month
                target_month = f"{y:04d}-{m:02d}"

            cycle = str(request.GET.get('cycle', request.data.get('cycle', 'hospital'))).lower().strip()
            if cycle in ['hospital', '26-25']:
                if m == 1:
                    prev_y, prev_m = y - 1, 12
                else:
                    prev_y, prev_m = y, m - 1
                from_date_str = f"{prev_y:04d}-{prev_m:02d}-26"
                to_date_str = f"{y:04d}-{m:02d}-25"
                period_key = f"{from_date_str}_{to_date_str}"
            else:
                _, last_d = calendar.monthrange(y, m)
                from_date_str = f"{y:04d}-{m:02d}-01"
                to_date_str = f"{y:04d}-{m:02d}-{last_d:02d}"
                period_key = target_month

        recalculate = str(request.GET.get('recalculate_attendance', '')).lower() in ['true', '1', 'yes'] or request.method == 'POST'
        
        # Check existing records
        from employees.views.common.utils import get_inactive_employee_ids, resolve_department_filter
        inactive_ids = get_inactive_employee_ids()

        exist_query = {'$or': [{'month': target_month}, {'periodKey': period_key}]}
        if from_date_in and to_date_in:
            exist_query = {'$or': [{'fromDate': from_date_str, 'toDate': to_date_str}, {'periodKey': period_key}, {'month': target_month}]}
        
        # Exclude disabled/inactive employees from existing payroll records
        existing_records = [r for r in payroll_col.find(exist_query) if str(r.get('employeeId', '')).strip() not in inactive_ids]
        existing_map = {str(r.get('employeeId')): r for r in existing_records if r.get('employeeId')}

        # Auto-recalculate if existing records are fragmented (fewer than 5 employees or missing department)
        has_valid_departments = any(r.get('department') for r in existing_records)
        if existing_records and (len(existing_records) < 5 or not has_valid_departments) and not recalculate:
            recalculate = True

        # Clean up any lingering draft payroll records for disabled employees
        if inactive_ids:
            try:
                payroll_col.delete_many({
                    'month': target_month,
                    'employeeId': {'$in': list(inactive_ids)},
                    'status': 'Draft'
                })
            except Exception:
                pass
        
        from employees.views.common.utils import get_request_user_hod_departments
        is_hod, hod_assigned_depts = get_request_user_hod_departments(request)

        # If requester is HOD, scope existing records strictly to their assigned departments
        if is_hod:
            if hod_assigned_depts:
                hod_allowed_lower = {d.lower().strip() for d in hod_assigned_depts}
                existing_records = [r for r in existing_records if str(r.get('department') or '').strip().lower() in hod_allowed_lower]
            else:
                existing_records = []

        department_filter = request.GET.get('department') or request.data.get('department')
        org_filter = str(request.GET.get('organizationUnit') or request.data.get('organizationUnit') or '').strip()
        dept_ctx = resolve_department_filter(department_filter)

        def _org_matches(doc_org):
            if not org_filter or org_filter == 'All':
                return True
            val = str(doc_org or 'Shanmuga Hospital').strip()
            return val.lower() == org_filter.lower()

        if org_filter and org_filter != 'All':
            existing_records = [r for r in existing_records if _org_matches(r.get('organizationUnit'))]

        # Build Department Summary across all existing records
        departments_summary = {}
        for r in existing_records:
            d_name = r.get('department') or 'Admin'
            if d_name not in departments_summary:
                departments_summary[d_name] = {
                    'department': d_name,
                    'totalEmployees': 0,
                    'totalGross': 0.0,
                    'totalNet': 0.0,
                    'status': r.get('departmentStatus', r.get('status', 'Draft')),
                    'hasHodEdits': False,
                    'hodApprovedBy': r.get('hodApprovedBy'),
                    'hodApprovedAt': r.get('hodApprovedAt'),
                    'adminApprovedBy': r.get('adminApprovedBy'),
                    'adminApprovedAt': r.get('adminApprovedAt'),
                }
            departments_summary[d_name]['totalEmployees'] += 1
            departments_summary[d_name]['totalGross'] += float(r.get('grossSalary', 0) or 0)
            departments_summary[d_name]['totalNet'] += float(r.get('netSalary', 0) or 0)
            if r.get('hasHodEdits') or (r.get('auditTrail') and len(r.get('auditTrail')) > 0):
                departments_summary[d_name]['hasHodEdits'] = True

        # Annotate attendance approval status from backend_diagnostics_attendance_approval
        approval_col = db['backend_diagnostics_attendance_approval']
        exist_appr_query = {'$or': [{'month': target_month}, {'periodKey': period_key}]}
        attendance_approvals = {r.get('department'): r for r in approval_col.find(exist_appr_query) if r.get('department')}

        for d_name, d_data in departments_summary.items():
            att_rec = attendance_approvals.get(d_name)
            if att_rec:
                d_data['attendanceStatus'] = att_rec.get('status', 'Draft')
                d_data['attendanceHodApprovedBy'] = att_rec.get('hodApprovedBy')
                d_data['attendanceHodApprovedAt'] = att_rec.get('hodApprovedAt')
                d_data['attendanceAdminApprovedBy'] = att_rec.get('adminApprovedBy')
                d_data['attendanceAdminApprovedAt'] = att_rec.get('adminApprovedAt')
            else:
                d_data['attendanceStatus'] = 'Draft'

        if request.method == 'GET' and existing_records and not recalculate:
            from employees.views.common.utils import is_admin_user
            req_is_admin = is_admin_user(request)

            records = []
            total_gross = 0.0
            total_net = 0.0
            total_deductions = 0.0
            
            for r in existing_records:
                r['_id'] = str(r['_id'])
                if dept_ctx['is_filtered'] and not dept_ctx['is_match'](r.get('department')):
                    continue
                records.append(r)
                total_gross += float(r.get('grossSalary', 0) or 0)
                total_net += float(r.get('netSalary', 0) or 0)
                total_deductions += float(r.get('totalDeductions', 0) or 0)

            # Strictly scope records and summary to HOD assigned departments if requester is HOD
            if is_hod and hod_assigned_depts:
                hod_allowed_lower = {d.lower().strip() for d in hod_assigned_depts}
                records = [r for r in records if str(r.get('department') or '').strip().lower() in hod_allowed_lower]
                departments_summary = {k: v for k, v in departments_summary.items() if str(k).strip().lower() in hod_allowed_lower}
                total_gross = sum(float(r.get('grossSalary', 0) or 0) for r in records)
                total_net = sum(float(r.get('netSalary', 0) or 0) for r in records)
                total_deductions = sum(float(r.get('totalDeductions', 0) or 0) for r in records)

            # Sanitize salary fields for non-Admin (HOD) users
            if not req_is_admin:
                for r in records:
                    r['basicSalary'] = 0
                    r['grossSalary'] = 0
                    r['netSalary'] = 0
                    r['netPayout'] = 0
                    r['lopDeduction'] = 0
                    r['lateDeduction'] = 0
                    r['totalDeductions'] = 0
                    r['pf'] = 0
                    r['esi'] = 0
                    r['professionalTax'] = 0
                    r['tdsDeduction'] = 0
                    r['messEb'] = 0
                    r['cautionDeposit'] = 0
                    r['uniformId'] = 0
                    r['vaccineDeduction'] = 0
                    r['fines'] = 0
                    r['otherDeductions'] = 0
                    r['pfEmployee'] = 0
                    r['pfEmployer'] = 0
                    r['esiEmployee'] = 0
                    r['esiEmployer'] = 0
                    r['otherAllowances'] = 0
                    r['canteenDeduction'] = 0
                    r['advanceDeduction'] = 0
                    r['bankDetails'] = {}
                    r['bankAccount'] = ''
                    r['ifscCode'] = ''
                    r['bankName'] = ''
                for d in departments_summary.values():
                    d['totalGross'] = 0.0
                    d['totalNet'] = 0.0
                total_gross = 0.0
                total_net = 0.0
                total_deductions = 0.0
                
            return Response({
                'month': target_month,
                'fromDate': from_date_str,
                'toDate': to_date_str,
                'periodKey': period_key,
                'status': existing_records[0].get('status', 'Draft') if existing_records else 'Draft',
                'isHOD': is_hod,
                'assignedDepartments': hod_assigned_depts if is_hod else [],
                'summary': {
                    'totalEmployees': len(records),
                    'totalGross': round(total_gross, 2),
                    'totalNetPayout': round(total_net, 2),
                    'totalDeductions': round(total_deductions, 2),
                    'departments': list(departments_summary.values())
                },
                'departmentsSummary': departments_summary,
                'records': records
            }, status=status.HTTP_200_OK)
            
        # Check if already locked / approved globally
        if existing_records and existing_records[0].get('status') == 'Approved' and not recalculate:
            return Response({
                'error': f'Payroll for {target_month} is Approved & Locked and cannot be regenerated.',
                'status': 'Approved'
            }, status=status.HTTP_400_BAD_REQUEST)

        # Generate or Refresh from profiles + live Duty Roster attendance calculations
        from employees.views.common.utils import get_inactive_employee_ids
        inactive_ids = get_inactive_employee_ids()

        profile_query = {}
        if dept_ctx['is_filtered']:
            profile_query = dict(dept_ctx['mongo_query'])
        all_profiles = [
            p for p in profiles_col.find(profile_query)
            if str(p.get('employeeId', '')).strip() not in inactive_ids and _org_matches(p.get('organizationUnit'))
        ]
        new_records = []
        now_ts = datetime.utcnow()
        
        # Calculate attendance metrics matching Duty Roster
        all_emp_ids = [str(p.get('employeeId', '')).strip() for p in all_profiles if p.get('employeeId')]
        treat_sp = str(request.GET.get('treat_sp_as_present', request.data.get('treat_sp_as_present', 'true'))).lower() in ['true', '1', 'yes']
        attendance_map, total_month_days = calculate_attendance_metrics_from_roster(
            target_month=target_month,
            employee_ids=all_emp_ids,
            treat_sp_as_present=treat_sp,
            from_date=from_date_str,
            to_date=to_date_str
        )
        
        total_gross = 0.0
        total_net = 0.0
        total_deductions = 0.0
        
        # Build canonical department lookup map
        depts_map = {}
        for d in db['backend_diagnostics_Departments'].find():
            c = d.get('department_code')
            n = d.get('department_name')
            if c and n:
                depts_map[str(c).strip()] = n.strip()
            if n:
                depts_map[n.strip().lower()] = n.strip()

        def get_clean_dept(raw_val):
            if not raw_val:
                return 'Admin'
            raw_s = str(raw_val).strip()
            if raw_s in depts_map:
                return depts_map[raw_s]
            if raw_s.lower() in depts_map:
                return depts_map[raw_s.lower()]
            return raw_s

        # Fetch any attendance regularizations for this period
        reg_col = db['backend_diagnostics_attendance_regularization']
        reg_records = list(reg_col.find({
            '$or': [{'month': target_month}, {'periodKey': period_key}]
        }))
        reg_map = {str(r.get('employeeId')): r for r in reg_records if r.get('employeeId')}

        for idx, p in enumerate(all_profiles, 1):
            emp_id = str(p.get('employeeId', '')).strip()
            if not emp_id:
                continue

            clean_dept = get_clean_dept(p.get('department'))
            pay_doc = build_employee_payroll_doc(
                profile=p,
                att_metric=attendance_map.get(emp_id),
                reg_doc=reg_map.get(emp_id),
                existing_doc=existing_map.get(emp_id),
                target_month=target_month,
                from_date_str=from_date_str,
                to_date_str=to_date_str,
                period_key=period_key,
                total_month_days=total_month_days,
                clean_dept=clean_dept,
                s_no=idx,
                now_ts=now_ts,
                preserve_manual_late=not recalculate,
            )
            gross = pay_doc['grossSalary']
            tot_ded = pay_doc['totalDeductions']
            net = pay_doc['netSalary']
            
            # Only persist to collection on explicit POST/PUT recalculation or approval
            if request.method in ['POST', 'PUT'] or recalculate:
                payroll_col.update_one(
                    {'month': target_month, 'employeeId': emp_id},
                    {'$set': pay_doc},
                    upsert=True
                )
            
            # For JSON serialization
            pay_doc['_id'] = str(pay_doc.get('_id', f"{target_month}_{emp_id}"))
            new_records.append(pay_doc)
            
            total_gross += gross
            total_net += net
            total_deductions += tot_ded

        # Recalculate department summary for newly generated records
        new_dept_summary = {}
        for r in new_records:
            d_name = r.get('department') or 'Admin'
            if d_name not in new_dept_summary:
                new_dept_summary[d_name] = {
                    'department': d_name,
                    'totalEmployees': 0,
                    'totalGross': 0.0,
                    'totalNet': 0.0,
                    'status': r.get('departmentStatus', 'Draft'),
                    'hasHodEdits': r.get('hasHodEdits', False),
                    'hodApprovedBy': r.get('hodApprovedBy'),
                    'hodApprovedAt': r.get('hodApprovedAt'),
                    'adminApprovedBy': r.get('adminApprovedBy'),
                    'adminApprovedAt': r.get('adminApprovedAt'),
                }
            new_dept_summary[d_name]['totalEmployees'] += 1
            new_dept_summary[d_name]['totalGross'] += float(r.get('grossSalary', 0) or 0)
            new_dept_summary[d_name]['totalNet'] += float(r.get('netSalary', 0) or 0)

        # Annotate attendance status
        approval_col = db['backend_diagnostics_attendance_approval']
        exist_appr_query = {'$or': [{'month': target_month}, {'periodKey': period_key}]}
        attendance_approvals = {r.get('department'): r for r in approval_col.find(exist_appr_query) if r.get('department')}

        for d_name, d_data in new_dept_summary.items():
            att_rec = attendance_approvals.get(d_name)
            if att_rec:
                d_data['attendanceStatus'] = att_rec.get('status', 'Draft')
                d_data['attendanceHodApprovedBy'] = att_rec.get('hodApprovedBy')
                d_data['attendanceAdminApprovedBy'] = att_rec.get('adminApprovedBy')
            else:
                d_data['attendanceStatus'] = 'Draft'

        # Strictly scope records and summary to HOD assigned departments if requester is HOD
        if is_hod and hod_assigned_depts:
            hod_allowed_lower = {d.lower().strip() for d in hod_assigned_depts}
            new_records = [r for r in new_records if str(r.get('department') or '').strip().lower() in hod_allowed_lower]
            new_dept_summary = {k: v for k, v in new_dept_summary.items() if str(k).strip().lower() in hod_allowed_lower}
            total_gross = sum(float(r.get('grossSalary', 0) or 0) for r in new_records)
            total_net = sum(float(r.get('netSalary', 0) or 0) for r in new_records)
            total_deductions = sum(float(r.get('totalDeductions', 0) or 0) for r in new_records)

        # Sanitize salary fields for non-Admin (HOD) users
        from employees.views.common.utils import is_admin_user
        if not is_admin_user(request):
            for r in new_records:
                r['basicSalary'] = 0
                r['grossSalary'] = 0
                r['netSalary'] = 0
                r['netPayout'] = 0
                r['lopDeduction'] = 0
                r['lateDeduction'] = 0
                r['totalDeductions'] = 0
                r['pf'] = 0
                r['esi'] = 0
                r['professionalTax'] = 0
                r['tdsDeduction'] = 0
                r['messEb'] = 0
                r['cautionDeposit'] = 0
                r['uniformId'] = 0
                r['vaccineDeduction'] = 0
                r['fines'] = 0
                r['otherDeductions'] = 0
                r['pfEmployee'] = 0
                r['pfEmployer'] = 0
                r['esiEmployee'] = 0
                r['esiEmployer'] = 0
                r['otherAllowances'] = 0
                r['canteenDeduction'] = 0
                r['advanceDeduction'] = 0
                r['bankDetails'] = {}
                r['bankAccount'] = ''
                r['ifscCode'] = ''
                r['bankName'] = ''
            for d in new_dept_summary.values():
                d['totalGross'] = 0.0
                d['totalNet'] = 0.0
            total_gross = 0.0
            total_net = 0.0
            total_deductions = 0.0

        return Response({
            'message': f"Payroll generated for {target_month} ({from_date_str} to {to_date_str}) matching Duty Roster",
            'month': target_month,
            'fromDate': from_date_str,
            'toDate': to_date_str,
            'periodKey': period_key,
            'status': 'Draft',
            'isHOD': is_hod,
            'assignedDepartments': hod_assigned_depts if is_hod else [],
            'summary': {
                'totalEmployees': len(new_records),
                'totalGross': round(total_gross, 2),
                'totalNetPayout': round(total_net, 2),
                'totalDeductions': round(total_deductions, 2),
                'departments': list(new_dept_summary.values())
            },
            'departmentsSummary': new_dept_summary,
            'records': new_records
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in monthly_payroll_view: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['PUT', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def update_payroll_entry(request):
    """
    Update adjustments for an employee in the monthly payroll.
    BLOCKED IF PAYROLL IS LOCKED / APPROVED BY ADMIN.
    Automatically captures audit trail / diff of changes made by HOD or Admin.
    """
    try:
        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        data = request.data
        
        entry_id = data.get('_id')
        month = data.get('month')
        emp_id = data.get('employeeId')
        
        query = {}
        if entry_id and ObjectId.is_valid(entry_id):
            query = {'_id': ObjectId(entry_id)}
        elif month and emp_id:
            query = {'month': month, 'employeeId': str(emp_id)}
        else:
            return Response({'error': 'Missing _id or (month, employeeId)'}, status=status.HTTP_400_BAD_REQUEST)
            
        existing = payroll_col.find_one(query)
        if not existing:
            # Fetch profile to populate missing metadata on upsert
            emp_prof = db['backend_diagnostics_profile'].find_one({'$or': [{'employeeId': str(emp_id)}, {'employeeId': int(emp_id) if str(emp_id).isdigit() else -1}]})
            emp_name = (emp_prof.get('employeeName') or emp_prof.get('name') or str(emp_id)) if emp_prof else str(emp_id)
            emp_dept = (emp_prof.get('department') or 'Admin') if emp_prof else 'Admin'
            emp_desig = (emp_prof.get('designation') or '') if emp_prof else ''

            from_d, to_d, p_key = '', '', month or ''
            if month and len(month) == 7:
                try:
                    parts = month.split('-')
                    y, m = int(parts[0]), int(parts[1])
                    prev_y, prev_m = (y - 1, 12) if m == 1 else (y, m - 1)
                    from_d = f"{prev_y:04d}-{prev_m:02d}-26"
                    to_d = f"{y:04d}-{m:02d}-25"
                    p_key = f"{from_d}_{to_d}"
                except Exception:
                    pass

            existing = {
                'month': month,
                'employeeId': str(emp_id),
                'employeeName': emp_name,
                'department': emp_dept,
                'designation': emp_desig,
                'fromDate': from_d,
                'toDate': to_d,
                'periodKey': p_key,
                'status': 'Draft',
                'departmentStatus': 'Draft'
            }

        # IMMUTABILITY CHECK: Reject if final monthly payroll is already Approved / Locked by Admin
        if existing.get('status') == 'Approved':
            return Response({
                'error': 'This payroll is Approved & Locked by Admin. Further edits and adjustments are strictly disabled.'
            }, status=status.HTTP_403_FORBIDDEN)

        editor_role = str(data.get('editorRole') or data.get('editor_role') or data.get('role') or '').strip()
        editor_id = str(data.get('editorId') or data.get('editor_id') or '').strip()
        editor_name = str(data.get('editorName') or data.get('editor_name') or '').strip()
        edit_reason = str(data.get('editReason') or data.get('edit_reason') or data.get('reason') or '').strip()

        # Strict enforcement: HODs cannot edit payroll or attendance entries in Payroll!
        from employees.views.common.utils import is_admin_user
        req_is_admin = is_admin_user(request)
        if 'HOD' in editor_role.upper() or not req_is_admin:
            return Response({
                'error': 'HOD payroll adjustments are disabled. Department attendance must be verified and approved in Attendance Approvals.'
            }, status=status.HTTP_403_FORBIDDEN)
            
        # Extract editable fields (preserve authoritative grossSalary if basic/hra/allowances weren't modified)
        basic = float(data.get('basicSalary', existing.get('basicSalary', 0)) or 0)
        hra = float(data.get('hra', existing.get('hra', 0)) or 0)
        allowances = float(data.get('allowances', existing.get('allowances', 0)) or 0)
        cl_encash = float(data.get('clEncashment', existing.get('clEncashment', 0)) or 0)
        incentives = float(data.get('incentives', existing.get('incentives', 0)) or 0)

        earnings_changed = (
            abs(basic - float(existing.get('basicSalary', 0) or 0)) > 0.01
            or abs(hra - float(existing.get('hra', 0) or 0)) > 0.01
            or abs(allowances - float(existing.get('allowances', 0) or 0)) > 0.01
        )
        if earnings_changed or not existing.get('grossSalary'):
            base_gross = basic + hra + allowances
        else:
            base_gross = float(existing.get('grossSalary', 0) or (basic + hra + allowances))
        gross = base_gross + cl_encash + incentives
        
        # Deductions
        from employees.views.common.utils import is_admin_user
        req_is_admin = is_admin_user(request)
        is_hod_editor = 'HOD' in editor_role.upper() or not req_is_admin

        total_m_days = existing.get('totalMonthDays', 30) or 30
        pres_days = float(data.get('presentDays', existing.get('presentDays', 0)) or 0)
        lop_days = float(data.get('lopDays', existing.get('lopDays', 0)) or 0)
        sp_days = int(data.get('spDays', existing.get('spDays', 0)) or 0)

        # If HOD edited attendance, compute LOP deduction server-side from true gross
        if is_hod_editor and total_m_days > 0 and gross > 0:
            daily_g = gross / total_m_days
            lop_ded = round(daily_g * lop_days, 2)
        else:
            lop_ded = float(data.get('lopDeduction', existing.get('lopDeduction', 0)) or 0)

        late_ded = float(data.get('lateDeduction', existing.get('lateDeduction', 0)) or 0)
        pf = float(data.get('pf', existing.get('pf', 0)) or 0)
        esi = float(data.get('esi', existing.get('esi', 0)) or 0)
        pt = float(data.get('professionalTax', existing.get('professionalTax', 0)) or 0)
        tds = float(data.get('tdsDeduction', existing.get('tdsDeduction', 0)) or 0)
        mess_eb = float(data.get('messEb', existing.get('messEb', 0)) or 0)
        caution = float(data.get('cautionDeposit', existing.get('cautionDeposit', 0)) or 0)
        uniform = float(data.get('uniformId', existing.get('uniformId', 0)) or 0)
        vaccine = float(data.get('vaccineDeduction', existing.get('vaccineDeduction', 0)) or 0)

        fines = float(data.get('fines', existing.get('fines', 0)) or 0)
        fine_remarks = str(data.get('fineRemarks', existing.get('fineRemarks', '')) or '').strip()
        other_ded = float(data.get('otherDeductions', existing.get('otherDeductions', 0)) or 0)
        other_ded_remarks = str(data.get('otherDeductionsRemarks') or data.get('remarks') or data.get('reason') or existing.get('otherDeductionsRemarks', '') or '').strip()

        # Enforcement: HOD CANNOT add or edit fines or otherDeductions
        if 'HOD' in editor_role.upper():
            if fines > 0 or other_ded > 0 or fine_remarks or other_ded_remarks:
                return Response({
                    'error': 'Fines and Other Deductions can only be added or modified by Admin with mandatory remarks.'
                }, status=status.HTTP_403_FORBIDDEN)

        # Mandatory remarks when adding Fine
        if fines > 0 and not fine_remarks:
            return Response({
                'error': 'Remarks are mandatory when adding a fine / penalty.'
            }, status=status.HTTP_400_BAD_REQUEST)

        # Mandatory remarks when adding Other Deductions
        if other_ded > 0 and not other_ded_remarks:
            return Response({
                'error': 'Remarks are mandatory when adding other deductions.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # Variable Allowances
        ot_allow = parse_payroll_num(data.get('overtimeAllowance', existing.get('overtimeAllowance', 0)))
        spec_allow = parse_payroll_num(data.get('specialAllowance', existing.get('specialAllowance', 0)))
        arrear = parse_payroll_num(data.get('arrear', existing.get('arrear', 0)))

        # Variable Deductions
        locker = parse_payroll_num(data.get('lockerKeyDeposit', existing.get('lockerKeyDeposit', 0)))
        id_card = parse_payroll_num(data.get('idCardDeduction', existing.get('idCardDeduction', 0)))
        manual_ded = parse_payroll_num(data.get('manualDeduction', existing.get('manualDeduction', 0)))

        earned_gross = parse_payroll_num(data.get('earnedGrossSalary', existing.get('earnedGrossSalary', base_gross)))
        if total_m_days > 0 and base_gross > 0 and 'lopDays' in data and 'earnedGrossSalary' not in data:
            pay_days = max(0.0, float(total_m_days) - lop_days)
            earned_gross = round((base_gross / float(total_m_days)) * pay_days, 2)

        temp_doc = {
            'earnedGrossSalary': earned_gross,
            'grossSalary': round(base_gross, 2),
            'overtimeAllowance': ot_allow,
            'specialAllowance': spec_allow,
            'incentives': incentives,
            'arrear': arrear,
            'clEncashment': cl_encash,
            'pf': pf,
            'esi': esi,
            'professionalTax': pt,
            'lockerKeyDeposit': locker,
            'uniformId': uniform,
            'idCardDeduction': id_card,
            'messEb': mess_eb,
            'otherDeductions': other_ded,
            'tdsDeduction': tds,
            'cautionDeposit': caution,
            'vaccineDeduction': vaccine,
            'fines': fines,
            'manualDeduction': manual_ded,
        }
        tot_ded, net = recalculate_payroll_totals(temp_doc)
        tot_var_allow = temp_doc['totalVariableAllowance']
        tot_fixed_ded = temp_doc['totalFixedDeductions']
        tot_var_ded = temp_doc['totalVariableDeductions']

        pay_mode = data.get('paymentMode', existing.get('paymentMode', 'Bank Transfer'))
        
        update_fields = {
            'basicSalary': basic,
            'hra': hra,
            'allowances': allowances,
            'grossSalary': round(base_gross, 2),
            'earnedGrossSalary': round(earned_gross, 2),
            'overtimeAllowance': round(ot_allow, 2),
            'specialAllowance': round(spec_allow, 2),
            'incentives': round(incentives, 2),
            'arrear': round(arrear, 2),
            'clEncashment': round(cl_encash, 2),
            'totalVariableAllowance': round(tot_var_allow, 2),
            
            'presentDays': pres_days,
            'lopDays': lop_days,
            'spDays': sp_days,
            'lopDeduction': round(lop_ded, 2),
            'lateDeduction': round(late_ded, 2),
            'pf': round(pf, 2),
            'esi': round(esi, 2),
            'professionalTax': round(pt, 2),
            'totalFixedDeductions': round(tot_fixed_ded, 2),
            'lockerKeyDeposit': round(locker, 2),
            'uniformId': round(uniform, 2),
            'idCardDeduction': round(id_card, 2),
            'tdsDeduction': round(tds, 2),
            'messEb': round(mess_eb, 2),
            'cautionDeposit': round(caution, 2),
            'vaccineDeduction': round(vaccine, 2),
            'fines': round(fines, 2),
            'fineRemarks': fine_remarks,
            'otherDeductions': round(other_ded, 2),
            'otherDeductionsRemarks': other_ded_remarks,
            'totalVariableDeductions': round(tot_var_ded, 2),
            'totalDeductions': round(tot_ded, 2),
            
            'netSalary': round(net, 2),
            'paymentMode': pay_mode,
            'updated_at': datetime.utcnow()
        }

        # Track changes for Audit Trail
        fields_to_check = [
            ('basicSalary', 'Basic Salary', basic),
            ('hra', 'HRA', hra),
            ('allowances', 'Allowances', allowances),
            ('clEncashment', 'CL Encashment', cl_encash),
            ('incentives', 'Incentives', incentives),
            ('presentDays', 'Present Days', pres_days),
            ('lopDays', 'LOP (Absent) Days', lop_days),
            ('spDays', 'Single Punch Days', sp_days),
            ('lopDeduction', 'LOP Deduction', round(lop_ded, 2)),
            ('lateDeduction', 'Late Deduction', round(late_ded, 2)),
            ('pf', 'PF Contribution', round(pf, 2)),
            ('esi', 'ESI Contribution', round(esi, 2)),
            ('professionalTax', 'Professional Tax', round(pt, 2)),
            ('tdsDeduction', 'TDS Deduction', round(tds, 2)),
            ('messEb', 'Mess/EB Deduction', round(mess_eb, 2)),
            ('cautionDeposit', 'Caution Deposit', round(caution, 2)),
            ('uniformId', 'Uniform Deduction', round(uniform, 2)),
            ('vaccineDeduction', 'Vaccine Deduction', round(vaccine, 2)),
            ('fines', 'Fines / Penalties', round(fines, 2)),
            ('fineRemarks', 'Fine Remarks', fine_remarks),
            ('otherDeductions', 'Other Deductions', round(other_ded, 2)),
            ('otherDeductionsRemarks', 'Other Deductions Remarks', other_ded_remarks),
            ('netSalary', 'Net Salary Payable', round(net, 2)),
            ('paymentMode', 'Payment Mode', pay_mode),
        ]

        field_diffs = []
        for f_key, f_label, new_val in fields_to_check:
            old_val = existing.get(f_key)
            if isinstance(new_val, (int, float)):
                old_num = float(old_val or 0)
                new_num = float(new_val or 0)
                if abs(old_num - new_num) > 0.001:
                    field_diffs.append({
                        'field': f_key,
                        'label': f_label,
                        'oldValue': old_num,
                        'newValue': new_num
                    })
            else:
                old_str = str(old_val or '').strip()
                new_str = str(new_val or '').strip()
                if old_str != new_str:
                    field_diffs.append({
                        'field': f_key,
                        'label': f_label,
                        'oldValue': old_str,
                        'newValue': new_str
                    })

        mongo_update = {'$set': update_fields}
        if field_diffs:
            audit_item = {
                'auditId': str(ObjectId()),
                'timestamp': datetime.utcnow().isoformat(),
                'editedBy': f"{editor_id} - {editor_name}" if (editor_id and editor_name) else (editor_name or editor_id or 'HOD'),
                'editorRole': editor_role or 'HOD',
                'reason': edit_reason or 'Adjustment made by HOD/Admin',
                'changes': field_diffs
            }
            mongo_update['$push'] = {'auditTrail': audit_item}
            if 'HOD' in editor_role.upper() or not editor_role:
                update_fields['hasHodEdits'] = True
                mongo_update['$set']['hasHodEdits'] = True
        
        payroll_col.update_one(query, mongo_update, upsert=True)
        updated = payroll_col.find_one(query)
        if updated:
            updated['_id'] = str(updated['_id'])
            if not req_is_admin:
                updated['basicSalary'] = 0
                updated['grossSalary'] = 0
                updated['netSalary'] = 0
                updated['netPayout'] = 0
                updated['lopDeduction'] = 0
                updated['lateDeduction'] = 0
                updated['totalDeductions'] = 0
                updated['pf'] = 0
                updated['esi'] = 0
                updated['professionalTax'] = 0
                updated['tdsDeduction'] = 0
                updated['messEb'] = 0
                updated['cautionDeposit'] = 0
                updated['uniformId'] = 0
                updated['vaccineDeduction'] = 0
                updated['fines'] = 0
                updated['otherDeductions'] = 0
                updated['bankDetails'] = {}
                cleaned_trail = []
                for audit in updated.get('auditTrail', []):
                    audit_copy = dict(audit)
                    raw_changes = audit.get('changes', [])
                    if isinstance(raw_changes, list):
                        audit_copy['changes'] = [
                            ch for ch in raw_changes 
                            if 'salary' not in str(ch.get('field', '')).lower()
                            and 'deduct' not in str(ch.get('field', '')).lower()
                            and str(ch.get('field', '')) not in ['basicSalary', 'hra', 'allowances', 'clEncashment', 'incentives', 'grossSalary', 'netSalary', 'pf', 'esi', 'professionalTax', 'tdsDeduction']
                        ]
                    cleaned_trail.append(audit_copy)
                updated['auditTrail'] = cleaned_trail
        
        return Response({
            'message': 'Payroll entry updated successfully',
            'record': updated,
            'changesLogged': len(field_diffs)
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in update_payroll_entry: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def approve_monthly_payroll(request):
    """
    Approve & Lock monthly payroll globally or department-wise.
    """
    try:
        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        month = request.data.get('month') or datetime.now().strftime('%Y-%m')
        dept_filter = request.data.get('department')
        org_filter = str(request.data.get('organizationUnit') or '').strip()

        update_query = {'month': month}
        if dept_filter and dept_filter != 'All':
            update_query['department'] = dept_filter
        if org_filter and org_filter != 'All':
            update_query['organizationUnit'] = {'$regex': f"^{re.escape(org_filter)}$", '$options': 'i'}

        res = payroll_col.update_many(
            update_query,
            {'$set': {
                'status': 'Approved',
                'departmentStatus': 'Admin_Approved',
                'approved_at': datetime.utcnow(),
                'adminApprovedAt': datetime.utcnow().isoformat(),
                'adminApprovedBy': request.data.get('adminName', 'Admin')
            }}
        )
        
        return Response({
            'message': f"Payroll for {month} successfully approved and locked. Modifications are now disabled.",
            'modifiedCount': res.modified_count
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def populate_month_payroll_if_missing(month):
    """
    Ensures draft payroll records exist in backend_diagnostics_payroll for the specified month
    using the standardized 26th-25th hospital cycle and unified payroll builder.
    """
    db = get_mongo_db()
    payroll_col = db['backend_diagnostics_payroll']
    if payroll_col.count_documents({'month': month}) > 10:
        return
        
    profiles_col = db['backend_diagnostics_profile']
    from employees.views.common.utils import get_inactive_employee_ids
    from employees.views.attendance_management.attendance_approval_views import get_period_dates
    inactive_ids = get_inactive_employee_ids()
    all_profiles = [p for p in profiles_col.find({}) if str(p.get('employeeId', '')).strip() not in inactive_ids]
    if not all_profiles:
        return

    month, from_date_str, to_date_str, period_key = get_period_dates(month, cycle='hospital')

    all_emp_ids = [str(p.get('employeeId', '')).strip() for p in all_profiles if p.get('employeeId')]
    attendance_map, total_month_days = calculate_attendance_metrics_from_roster(
        target_month=month,
        employee_ids=all_emp_ids,
        treat_sp_as_present=True,
        from_date=from_date_str,
        to_date=to_date_str
    )

    depts_map = {}
    for d in db['backend_diagnostics_Departments'].find():
        c = d.get('department_code')
        n = d.get('department_name')
        if c and n:
            depts_map[c.lower().strip()] = n.strip()
            depts_map[n.lower().strip()] = n.strip()

    reg_col = db['backend_diagnostics_attendance_regularization']
    reg_records = list(reg_col.find({'$or': [{'month': month}, {'periodKey': period_key}]}))
    reg_map = {str(r.get('employeeId')): r for r in reg_records if r.get('employeeId')}

    now_ts = datetime.utcnow()
    for idx, prof in enumerate(all_profiles, 1):
        emp_id = str(prof.get('employeeId', '')).strip()
        if not emp_id or emp_id in inactive_ids:
            continue
        dept_raw = prof.get('department') or prof.get('department_name') or 'Admin'
        dept_clean = depts_map.get(str(dept_raw).lower().strip(), dept_raw)

        doc = build_employee_payroll_doc(
            profile=prof,
            att_metric=attendance_map.get(emp_id),
            reg_doc=reg_map.get(emp_id),
            existing_doc=None,
            target_month=month,
            from_date_str=from_date_str,
            to_date_str=to_date_str,
            period_key=period_key,
            total_month_days=total_month_days,
            clean_dept=dept_clean,
            s_no=idx,
            now_ts=now_ts,
        )
        payroll_col.update_one(
            {'month': month, 'employeeId': emp_id},
            {'$setOnInsert': doc},
            upsert=True
        )


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def department_payroll_action(request):
    """
    Multi-Tier Approval Action for Payroll:
    - hod_approve: HOD verifies & approves their department payroll. Department status -> 'HOD_Approved'
    - hod_reject: HOD cancels approval / returns to draft.
    - admin_approve: Admin final approval & lock. Strictly blocked if not yet HOD_Approved (unless force override).
    - admin_reject: Admin returns department to Draft with remarks for HOD to correct.
    """
    try:
        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        data = request.data
        
        action = data.get('action')  # 'hod_approve', 'hod_reject', 'admin_approve', 'admin_reject'
        dept_input = data.get('department')
        month = data.get('month') or data.get('periodKey') or datetime.now().strftime('%Y-%m')
        from_date = data.get('fromDate') or data.get('from_date')
        to_date = data.get('toDate') or data.get('to_date')
        user_id = data.get('userId') or data.get('user_id') or 'system'
        user_name = data.get('userName') or data.get('user_name') or 'User'
        reason = data.get('reason') or ''
        override = data.get('override', False)

        if not dept_input or dept_input == 'All':
            return Response({'error': 'Specific department is required for department action'}, status=status.HTTP_400_BAD_REQUEST)

        # Ensure draft payroll records exist in MongoDB collection
        populate_month_payroll_if_missing(month)

        from employees.views.common.utils import resolve_department_filter, get_inactive_employee_ids
        dept_ctx = resolve_department_filter(dept_input)
        inactive_ids = get_inactive_employee_ids()
        
        query = {'month': month}
        if from_date and to_date:
            query = {'$or': [
                {'fromDate': str(from_date), 'toDate': str(to_date)},
                {'month': month},
                {'periodKey': f"{from_date}_{to_date}"}
            ]}

        dept_cond = {'$regex': f"^{re.escape(str(dept_input).strip())}$", '$options': 'i'}
        
        # Build comprehensive match criteria (exact name/code, target terms, employee IDs)
        conds = [{'department': dept_cond}]
        if dept_ctx.get('target_terms'):
            for t in dept_ctx['target_terms']:
                conds.append({'department': {'$regex': f"^{re.escape(t)}$", '$options': 'i'}})
        if dept_ctx.get('matching_employee_ids'):
            conds.append({'employeeId': {'$in': list(dept_ctx['matching_employee_ids'])}})
        
        dept_query = {'$and': [query, {'$or': conds}]}
        records = [r for r in payroll_col.find(dept_query) if str(r.get('employeeId', '')).strip() not in inactive_ids]
        
        # Fallback: substring match if still not found
        if not records:
            sub_cond = {'department': {'$regex': re.escape(str(dept_input).strip()), '$options': 'i'}}
            records = [r for r in payroll_col.find({'$and': [query, sub_cond]}) if str(r.get('employeeId', '')).strip() not in inactive_ids]

        if not records:
            return Response({'error': f'No payroll records found for department "{dept_input}" in {month}'}, status=status.HTTP_404_NOT_FOUND)

        matched_ids = [str(r.get('employeeId')).strip() for r in records if r.get('employeeId')]
        now_iso = datetime.utcnow().isoformat()
        editor_label = f"{user_id} - {user_name}" if user_id != 'system' else user_name

        update_filter = {'month': month, 'employeeId': {'$in': matched_ids}}

        if action == 'hod_approve':
            # Verify not already Admin_Approved
            if any(r.get('status') == 'Approved' or r.get('departmentStatus') == 'Admin_Approved' for r in records):
                return Response({'error': 'This department is already Approved & Locked by Admin.'}, status=status.HTTP_400_BAD_REQUEST)

            res = payroll_col.update_many(
                update_filter,
                {'$set': {
                    'departmentStatus': 'HOD_Approved',
                    'hodApprovedBy': editor_label,
                    'hodApprovedAt': now_iso,
                    'hodRemarks': reason,
                    'updated_at': datetime.utcnow()
                }}
            )
            return Response({
                'message': f"Department '{dept_input}' verified & approved by HOD successfully. Ready for Admin approval.",
                'department': dept_input,
                'status': 'HOD_Approved',
                'modifiedCount': res.modified_count
            }, status=status.HTTP_200_OK)

        elif action == 'hod_reject':
            # HOD reverts their approval back to draft
            if any(r.get('status') == 'Approved' or r.get('departmentStatus') == 'Admin_Approved' for r in records):
                return Response({'error': 'Cannot revert: Department is already Approved & Locked by Admin.'}, status=status.HTTP_400_BAD_REQUEST)

            res = payroll_col.update_many(
                update_filter,
                {'$set': {
                    'departmentStatus': 'Draft',
                    'hodApprovedBy': None,
                    'hodApprovedAt': None,
                    'updated_at': datetime.utcnow()
                }}
            )
            return Response({
                'message': f"Department '{dept_input}' status reverted to Draft by HOD.",
                'department': dept_input,
                'status': 'Draft',
                'modifiedCount': res.modified_count
            }, status=status.HTTP_200_OK)

        elif action == 'admin_approve':
            # STRICT REQUIREMENT: HOD must have verified & approved first!
            unapproved = [r for r in records if r.get('departmentStatus') != 'HOD_Approved']
            if unapproved and not override:
                return Response({
                    'error': f"Cannot approve department '{dept_input}'. HOD approval has not been completed yet (Current Status: {records[0].get('departmentStatus', 'Draft')}). HOD must verify & approve first.",
                    'requiresHodApproval': True,
                    'currentStatus': records[0].get('departmentStatus', 'Draft')
                }, status=status.HTTP_400_BAD_REQUEST)

            res = payroll_col.update_many(
                update_filter,
                {'$set': {
                    'departmentStatus': 'Admin_Approved',
                    'status': 'Approved',
                    'adminApprovedBy': editor_label,
                    'adminApprovedAt': now_iso,
                    'adminRemarks': reason,
                    'approved_at': datetime.utcnow(),
                    'updated_at': datetime.utcnow()
                }}
            )
            return Response({
                'message': f"Department '{dept_input}' Final Approved & Locked by Admin.",
                'department': dept_input,
                'status': 'Admin_Approved',
                'modifiedCount': res.modified_count
            }, status=status.HTTP_200_OK)

        elif action == 'admin_reject':
            # Admin returns department back to HOD for revision
            res = payroll_col.update_many(
                update_filter,
                {'$set': {
                    'departmentStatus': 'Draft',
                    'status': 'Draft',
                    'adminRejectionReason': reason,
                    'rejectedBy': editor_label,
                    'rejectedAt': now_iso,
                    'updated_at': datetime.utcnow()
                }}
            )
            return Response({
                'message': f"Department '{dept_input}' returned to HOD for revision.",
                'department': dept_input,
                'status': 'Draft',
                'modifiedCount': res.modified_count
            }, status=status.HTTP_200_OK)

        else:
            return Response({'error': f"Unknown action '{action}'"}, status=status.HTTP_400_BAD_REQUEST)

    except Exception as e:
        logger.error(f"Error in department_payroll_action: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def payroll_audit_trail_view(request):
    """
    Retrieve audit trail and HOD modifications for payroll.
    """
    try:
        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        
        month = request.GET.get('month')
        from_date = request.GET.get('fromDate') or request.GET.get('from_date')
        to_date = request.GET.get('toDate') or request.GET.get('to_date')
        department = request.GET.get('department')
        emp_id = request.GET.get('employeeId')
        
        query = {}
        if month:
            query['month'] = month
        if from_date and to_date:
            query['fromDate'] = from_date
            query['toDate'] = to_date
        if emp_id:
            query['employeeId'] = str(emp_id)
        if department and department != 'All':
            from employees.views.common.utils import resolve_department_filter
            dept_ctx = resolve_department_filter(department)
            if dept_ctx['is_filtered']:
                query.update(dept_ctx['mongo_query'])

        # Only fetch records that have had edits
        query['$or'] = [
            {'hasHodEdits': True},
            {'auditTrail.0': {'$exists': True}}
        ]

        records = list(payroll_col.find(query, {
            '_id': 1,
            'employeeId': 1,
            'employeeName': 1,
            'department': 1,
            'designation': 1,
            'month': 1,
            'fromDate': 1,
            'toDate': 1,
            'departmentStatus': 1,
            'status': 1,
            'hasHodEdits': 1,
            'auditTrail': 1,
            'grossSalary': 1,
            'netSalary': 1,
            'lopDays': 1,
        }))

        from employees.views.common.utils import is_admin_user
        req_is_admin = is_admin_user(request)

        for r in records:
            r['_id'] = str(r['_id'])
            if not req_is_admin:
                r.pop('grossSalary', None)
                r.pop('netSalary', None)
                cleaned_trail = []
                for audit in r.get('auditTrail', []):
                    audit_copy = dict(audit)
                    raw_changes = audit.get('changes', [])
                    if isinstance(raw_changes, list):
                        audit_copy['changes'] = [
                            ch for ch in raw_changes 
                            if 'salary' not in str(ch.get('field', '')).lower()
                            and 'deduct' not in str(ch.get('field', '')).lower()
                            and str(ch.get('field', '')) not in ['basicSalary', 'hra', 'allowances', 'clEncashment', 'incentives', 'grossSalary', 'netSalary', 'pf', 'esi', 'professionalTax', 'tdsDeduction']
                        ]
                    elif isinstance(raw_changes, dict):
                        audit_copy['changes'] = {
                            k: v for k, v in raw_changes.items()
                            if 'salary' not in str(k).lower()
                            and 'deduct' not in str(k).lower()
                            and str(k) not in ['basicSalary', 'hra', 'allowances', 'clEncashment', 'incentives', 'grossSalary', 'netSalary', 'pf', 'esi', 'professionalTax', 'tdsDeduction']
                        }
                    cleaned_trail.append(audit_copy)
                r['auditTrail'] = cleaned_trail

        return Response({
            'totalModifiedEmployees': len(records),
            'records': records
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in payroll_audit_trail_view: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def purge_draft_payrolls(request):
    """
    Purges unapproved/draft payroll records for a selected month,
    allowing a clean restart strictly from HR-approved attendance records.
    Approved/Locked records are preserved.
    """
    try:
        from employees.views.common.utils import is_admin_user
        if not is_admin_user(request):
            return Response({'error': 'Permission denied: Purging draft payroll is restricted to Admin users only.'}, status=status.HTTP_403_FORBIDDEN)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        month = request.data.get('month') or request.GET.get('month')
        if not month:
            return Response({'error': 'Month parameter (YYYY-MM) is required'}, status=status.HTTP_400_BAD_REQUEST)

        # Strictly only delete Draft status records for the target month (optionally scoped to organizationUnit)
        org_filter = str(request.data.get('organizationUnit') or request.GET.get('organizationUnit') or '').strip()
        delete_query = {
            'month': month,
            '$or': [
                {'status': 'Draft'},
                {'status': {'$exists': False}},
                {'status': None},
                {'departmentStatus': 'Draft'},
                {'departmentStatus': 'Pending_Attendance_Approval'},
                {'departmentStatus': {'$exists': False}},
                {'departmentStatus': None}
            ]
        }
        if org_filter and org_filter != 'All':
            delete_query['organizationUnit'] = {'$regex': f"^{re.escape(org_filter)}$", '$options': 'i'}
        res = payroll_col.delete_many(delete_query)

        return Response({
            'success': True,
            'message': f"Purged {res.deleted_count} draft payroll record(s) for {month}. Ready for fresh sync from Attendance Approvals.",
            'deletedCount': res.deleted_count,
            'month': month
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in purge_draft_payrolls: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def export_bank_transfer_sheet(request):
    """
    Generate CSV file for Bank Transfer (NEFT/RTGS Batch).
    """
    try:
        from employees.views.common.utils import is_admin_user
        if not is_admin_user(request):
            return Response({'error': 'Permission denied: Salary exports are restricted to Admin users only.'}, status=status.HTTP_403_FORBIDDEN)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        month = request.GET.get('month') or datetime.now().strftime('%Y-%m')
        org_filter = str(request.GET.get('organizationUnit') or '').strip()
        
        from employees.views.common.utils import get_inactive_employee_ids
        inactive_ids = get_inactive_employee_ids()
        q = {'month': month}
        if org_filter and org_filter != 'All':
            q['organizationUnit'] = {'$regex': f"^{re.escape(org_filter)}$", '$options': 'i'}
        records = [r for r in payroll_col.find(q) if str(r.get('employeeId', '')).strip() not in inactive_ids]
        if not records:
            return Response({'error': f'No payroll records found for {month}'}, status=status.HTTP_404_NOT_FOUND)
            
        output = io.StringIO()
        writer = csv.writer(output)
        
        # Header
        writer.writerow([
            'S.No', 'Employee ID', 'Beneficiary Name', 'Bank Name', 
            'Account Number', 'IFSC Code', 'Payment Mode', 'Net Amount (INR)', 'Month'
        ])
        
        for idx, r in enumerate(records, 1):
            writer.writerow([
                idx,
                r.get('employeeId', ''),
                r.get('employeeName', ''),
                r.get('bankName', 'N/A'),
                r.get('accountNumber', 'N/A'),
                r.get('ifscCode', 'N/A'),
                r.get('paymentMode', 'Bank Transfer'),
                f"{float(r.get('netSalary', 0)):.2f}",
                month
            ])
            
        response = HttpResponse(output.getvalue(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="Shanmuga_Hospital_Bank_Payout_{month}.csv"'
        return response

    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def export_pf_ecr(request):
    """
    Generate Statutory EPFO ECR (Electronic Challan cum Return) CSV / Text file.
    """
    try:
        from employees.views.common.utils import is_admin_user
        if not is_admin_user(request):
            return Response({'error': 'Permission denied: PF ECR exports are restricted to Admin users only.'}, status=status.HTTP_403_FORBIDDEN)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        profiles_col = db['backend_diagnostics_profile']
        month = request.GET.get('month') or datetime.now().strftime('%Y-%m')
        org_filter = str(request.GET.get('organizationUnit') or '').strip()
        
        from employees.views.common.utils import get_inactive_employee_ids
        inactive_ids = get_inactive_employee_ids()

        q_pf = {'month': month, 'pf': {'$gt': 0}}
        if org_filter and org_filter != 'All':
            q_pf['organizationUnit'] = {'$regex': f"^{re.escape(org_filter)}$", '$options': 'i'}
        records = list(payroll_col.find(q_pf))
        if not records:
            q_all = {'month': month}
            if org_filter and org_filter != 'All':
                q_all['organizationUnit'] = {'$regex': f"^{re.escape(org_filter)}$", '$options': 'i'}
            records = list(payroll_col.find(q_all))
        records = [r for r in records if str(r.get('employeeId', '')).strip() not in inactive_ids]
            
        if not records:
            return Response({'error': f'No payroll records found for {month}'}, status=status.HTTP_404_NOT_FOUND)

        # UAN Mapping from profile KYC
        profile_map = {
            str(p.get('employeeId', '')): p.get('kycDetails', {})
            for p in profiles_col.find({}, {'employeeId': 1, 'kycDetails': 1})
        }

        output = io.StringIO()
        writer = csv.writer(output)
        
        # Header
        writer.writerow([
            'UAN', 'Member Name', 'Gross Wages', 'EPF Wages', 'EPS Wages', 'EDLI Wages',
            'EE Share (12%)', 'ER EPS Share (8.33%)', 'ER EPF Share (3.67%)', 'NCP Days', 'Refund of Advances'
        ])

        for r in records:
            emp_id = str(r.get('employeeId', '')).strip()
            kyc = profile_map.get(emp_id, {}) or {}
            uan = kyc.get('uanNumber') or f"100{emp_id.zfill(9)}"
            name = r.get('employeeName', 'N/A')
            gross = float(r.get('grossSalary', 0) or 0)
            basic = float(r.get('basicSalary', 0) or 0)
            
            # Statutory Capping at 25000 (New EPFO Rules: Wage ceiling ₹25,000, Max PF ₹3,000)
            epf_wages = min(basic, 25000.0) if basic > 0 else 0.0
            eps_wages = min(basic, 25000.0) if basic > 0 else 0.0
            edli_wages = min(basic, 25000.0) if basic > 0 else 0.0
            
            ee_pf = round(epf_wages * 0.12)
            er_eps = round(eps_wages * 0.0833)
            er_epf = max(0, ee_pf - er_eps)
            ncp_days = int(r.get('lopDays', 0) or 0)

            writer.writerow([
                uan,
                name,
                f"{gross:.2f}",
                f"{epf_wages:.2f}",
                f"{eps_wages:.2f}",
                f"{edli_wages:.2f}",
                ee_pf,
                er_eps,
                er_epf,
                ncp_days,
                0
            ])

        response = HttpResponse(output.getvalue(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="Shanmuga_Hospital_PF_ECR_{month}.csv"'
        return response

    except Exception as e:
        logger.error(f"Error in export_pf_ecr: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def export_esi_return(request):
    """
    Generate Statutory ESIC Monthly Contribution Return CSV.
    """
    try:
        from employees.views.common.utils import is_admin_user
        if not is_admin_user(request):
            return Response({'error': 'Permission denied: ESI exports are restricted to Admin users only.'}, status=status.HTTP_403_FORBIDDEN)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        profiles_col = db['backend_diagnostics_profile']
        month = request.GET.get('month') or datetime.now().strftime('%Y-%m')
        org_filter = str(request.GET.get('organizationUnit') or '').strip()
        
        from employees.views.common.utils import get_inactive_employee_ids
        inactive_ids = get_inactive_employee_ids()

        q_esi = {'month': month, 'esi': {'$gt': 0}}
        if org_filter and org_filter != 'All':
            q_esi['organizationUnit'] = {'$regex': f"^{re.escape(org_filter)}$", '$options': 'i'}
        records = list(payroll_col.find(q_esi))
        if not records:
            q_esi_fb = {'month': month, 'grossSalary': {'$lte': 21000, '$gt': 0}}
            if org_filter and org_filter != 'All':
                q_esi_fb['organizationUnit'] = {'$regex': f"^{re.escape(org_filter)}$", '$options': 'i'}
            records = list(payroll_col.find(q_esi_fb))
        records = [r for r in records if str(r.get('employeeId', '')).strip() not in inactive_ids]
            
        if not records:
            return Response({'error': f'No ESI applicable records found for {month}'}, status=status.HTTP_404_NOT_FOUND)

        # Profile Insurance Mapping
        profile_map = {
            str(p.get('employeeId', '')): p.get('kycDetails', {})
            for p in profiles_col.find({}, {'employeeId': 1, 'kycDetails': 1})
        }

        output = io.StringIO()
        writer = csv.writer(output)
        
        # Header
        writer.writerow([
            'IP Number (ESI No)', 'IP Name', 'No of Days Worked', 'Total Monthly Wages',
            'Employee Contribution (0.75%)', 'Employer Contribution (3.25%)', 'Total ESI Remittance', 'Reason Code'
        ])

        for r in records:
            emp_id = str(r.get('employeeId', '')).strip()
            kyc = profile_map.get(emp_id, {}) or {}
            ip_num = kyc.get('esiNumber') or kyc.get('insuranceNumber') or f"5200{emp_id.zfill(6)}"
            name = r.get('employeeName', 'N/A')
            
            total_days = int(r.get('totalMonthDays', 30) or 30)
            lop_days = int(r.get('lopDays', 0) or 0)
            working_days = max(0, total_days - lop_days)
            
            gross = float(r.get('grossSalary', 0) or 0)
            ee_esi = round(gross * 0.0075, 2)
            er_esi = round(gross * 0.0325, 2)
            total_esi = round(ee_esi + er_esi, 2)
            reason_code = 0 if working_days > 0 else 1

            writer.writerow([
                ip_num,
                name,
                working_days,
                f"{gross:.2f}",
                f"{ee_esi:.2f}",
                f"{er_esi:.2f}",
                f"{total_esi:.2f}",
                reason_code
            ])

        response = HttpResponse(output.getvalue(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="Shanmuga_Hospital_ESI_Monthly_Return_{month}.csv"'
        return response

    except Exception as e:
        logger.error(f"Error in export_esi_return: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def export_payroll_csv(request):
    """
    Generate Comprehensive Master Payroll CSV Report.
    Includes Employee details, Duty Roster attendance, Regularization notes,
    Gross earnings, Statutory deductions (PF, ESI, PT), Absent LOP, Late Shortfall LOP,
    Other Deductions + Mandatory Remarks, TDS, Mess/EB, Fines, Net Salary, and Approval Statuses.
    """
    try:
        from employees.views.common.utils import is_admin_user, get_inactive_employee_ids, resolve_department_filter
        if not is_admin_user(request):
            return Response({'error': 'Permission denied: Master Payroll CSV export is restricted to Admin users only.'}, status=status.HTTP_403_FORBIDDEN)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        month = request.GET.get('month') or datetime.now().strftime('%Y-%m')
        from_date = request.GET.get('fromDate') or request.GET.get('from_date')
        to_date = request.GET.get('toDate') or request.GET.get('to_date')
        department = request.GET.get('department')
        org_filter = str(request.GET.get('organizationUnit') or '').strip()
        
        query = {'month': month}
        if from_date and to_date:
            query = {'$or': [
                {'fromDate': str(from_date), 'toDate': str(to_date)},
                {'month': month},
                {'periodKey': f"{from_date}_{to_date}"}
            ]}

        if department and department != 'All':
            dept_ctx = resolve_department_filter(department)
            if dept_ctx['is_filtered']:
                query.update(dept_ctx['mongo_query'])

        if org_filter and org_filter != 'All':
            query['organizationUnit'] = {'$regex': f"^{re.escape(org_filter)}$", '$options': 'i'}

        inactive_ids = get_inactive_employee_ids()
        records = [r for r in payroll_col.find(query).sort([('department', 1), ('employeeName', 1)]) if str(r.get('employeeId', '')).strip() not in inactive_ids]

        if not records:
            records = [r for r in payroll_col.find({'month': month}).sort([('department', 1), ('employeeName', 1)]) if str(r.get('employeeId', '')).strip() not in inactive_ids]

        if not records:
            return Response({'error': f'No payroll records found for {month}'}, status=status.HTTP_404_NOT_FOUND)

        output = io.StringIO()
        writer = csv.writer(output)

        # Master CSV Header
        writer.writerow([
            'S.No', 'Employee ID', 'Employee Name', 'Department', 'Designation',
            'Bank Name', 'Account Number', 'IFSC Code', 'Payment Mode',
            'Total Month Days', 'Present Days', 'Absent (LOP) Days', 'Late Shortfall (LOP) Days', 'Total LOP Days',
            'Basic Salary (INR)', 'HRA (INR)', 'Allowances (INR)', 'CL Encashment (INR)', 'Incentives (INR)', 'Gross Salary (INR)',
            'Absent LOP Deduction (INR)', 'Late Shortfall Deduction (INR)', 'PF (INR)', 'ESI (INR)', 'Professional Tax (INR)',
            'TDS Deduction (INR)', 'Mess / EB (INR)', 'Caution Deposit (INR)', 'Uniform / ID (INR)', 'Vaccine Deduction (INR)',
            'Fines (INR)', 'Fine Remarks', 'Other Deductions (INR)', 'Other Deductions Remarks',
            'Total Deductions (INR)', 'Net Salary (INR)',
            'Attendance Locked', 'Department Approval Status', 'Overall Status', 'Approved By', 'Approved At'
        ])

        for idx, r in enumerate(records, 1):
            writer.writerow([
                idx,
                r.get('employeeId', ''),
                r.get('employeeName', ''),
                r.get('department', ''),
                r.get('designation', ''),
                r.get('bankName', 'N/A'),
                r.get('accountNumber', 'N/A'),
                r.get('ifscCode', 'N/A'),
                r.get('paymentMode', 'Bank Transfer'),
                r.get('totalMonthDays', 0),
                r.get('presentDays', 0),
                r.get('absentLopDays', r.get('lopDays', 0)),
                r.get('lateLopDays', 0),
                r.get('lopDays', 0),
                f"{float(r.get('basicSalary', 0) or 0):.2f}",
                f"{float(r.get('hra', 0) or 0):.2f}",
                f"{float(r.get('allowances', 0) or 0):.2f}",
                f"{float(r.get('clEncashment', 0) or 0):.2f}",
                f"{float(r.get('incentives', 0) or 0):.2f}",
                f"{float(r.get('grossSalary', 0) or 0):.2f}",
                f"{float(r.get('lopDeduction', 0) or 0):.2f}",
                f"{float(r.get('lateDeduction', 0) or 0):.2f}",
                f"{float(r.get('pf', 0) or 0):.2f}",
                f"{float(r.get('esi', 0) or 0):.2f}",
                f"{float(r.get('professionalTax', 0) or 0):.2f}",
                f"{float(r.get('tdsDeduction', 0) or 0):.2f}",
                f"{float(r.get('messEb', 0) or 0):.2f}",
                f"{float(r.get('cautionDeposit', 0) or 0):.2f}",
                f"{float(r.get('uniformId', 0) or 0):.2f}",
                f"{float(r.get('vaccineDeduction', 0) or 0):.2f}",
                f"{float(r.get('fines', 0) or 0):.2f}",
                r.get('fineRemarks', ''),
                f"{float(r.get('otherDeductions', 0) or 0):.2f}",
                r.get('otherDeductionsRemarks', ''),
                f"{float(r.get('totalDeductions', 0) or 0):.2f}",
                f"{float(r.get('netSalary', 0) or 0):.2f}",
                'Yes' if r.get('attendanceLocked') else 'No',
                r.get('departmentStatus', 'Draft'),
                r.get('status', 'Draft'),
                r.get('adminApprovedBy') or r.get('hodApprovedBy') or 'Pending',
                r.get('adminApprovedAt') or r.get('hodApprovedAt') or '-'
            ])

        response = HttpResponse(output.getvalue(), content_type='text/csv; charset=utf-8')
        dept_tag = f"_{department}" if department and department != 'All' else ""
        response['Content-Disposition'] = f'attachment; filename="Shanmuga_Hospital_Master_Payroll_{month}{dept_tag}.csv"'
        return response

    except Exception as e:
        logger.error(f"Error in export_payroll_csv: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def download_payslip_html(request, employee_id):
    """
    Returns printable hospital payslip HTML.
    """
    try:
        from employees.views.common.utils import is_admin_user
        if not is_admin_user(request):
            requester_id = (
                request.headers.get('X-Employee-ID') or
                request.headers.get('auth-user-id') or
                request.headers.get('auth_user_id') or
                request.GET.get('auth_user_id') or
                ''
            ).strip()
            if not requester_id:
                auth_header = request.headers.get('Authorization') or request.META.get('HTTP_AUTHORIZATION')
                if auth_header:
                    from employees.token_utils import decode_employee_token
                    payload = decode_employee_token(auth_header)
                    if payload and payload.get('employee_id'):
                        requester_id = str(payload['employee_id']).strip()
            if not requester_id or requester_id != str(employee_id).strip():
                return Response({'error': 'Permission denied: You can only access your own payslip.'}, status=status.HTTP_403_FORBIDDEN)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        month = request.GET.get('month') or datetime.now().strftime('%Y-%m')
        
        record = payroll_col.find_one({'employeeId': str(employee_id), 'month': month})
        if not record:
            record = payroll_col.find_one({'employeeId': str(employee_id)})
            
        if not record:
            return Response({'error': 'Payslip not found'}, status=status.HTTP_404_NOT_FOUND)
            
        emp_name = record.get('employeeName', 'N/A')
        dept = record.get('department', 'N/A')
        desig = record.get('designation', 'N/A')
        basic = float(record.get('basicSalary', 0))
        hra = float(record.get('hra', 0))
        allowances = float(record.get('allowances', 0))
        cl = float(record.get('clEncashment', 0))
        gross = float(record.get('grossSalary', basic))
        
        present_days = record.get('presentDays', 0)
        lop_days = record.get('lopDays', 0)
        
        lop = float(record.get('lopDeduction', 0))
        pf = float(record.get('pf', 0))
        esi = float(record.get('esi', 0))
        pt = float(record.get('professionalTax', 0))
        tds = float(record.get('tdsDeduction', 0))
        mess = float(record.get('messEb', 0))
        other_ded = float(record.get('otherDeductions', 0)) + float(record.get('fines', 0)) + float(record.get('uniformId', 0))
        total_ded = float(record.get('totalDeductions', 0))
        net = float(record.get('netSalary', gross - total_ded))
        
        html_content = f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Payslip - {emp_name} ({month})</title>
    <style>
        body {{ font-family: 'Helvetica Neue', Arial, sans-serif; margin: 20px; color: #1e293b; background: #fff; }}
        .payslip-box {{ max-width: 800px; margin: auto; border: 2px solid #0f172a; padding: 25px; border-radius: 8px; }}
        .header {{ text-align: center; border-bottom: 2px solid #0f172a; padding-bottom: 15px; margin-bottom: 15px; }}
        .header h1 {{ margin: 0; font-size: 24px; color: #0284c7; text-transform: uppercase; }}
        .header p {{ margin: 3px 0; font-size: 13px; color: #64748b; }}
        .payslip-title {{ font-size: 16px; font-weight: bold; margin-top: 10px; color: #0f172a; background: #f1f5f9; padding: 6px; }}
        .info-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 20px; font-size: 13px; }}
        .info-item {{ display: flex; justify-content: space-between; border-bottom: 1px dashed #cbd5e1; padding-bottom: 4px; }}
        .table-section {{ display: flex; gap: 20px; margin-bottom: 20px; }}
        .table-col {{ flex: 1; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
        th {{ background: #0f172a; color: #fff; padding: 8px; text-align: left; }}
        td {{ padding: 8px; border-bottom: 1px solid #e2e8f0; }}
        .amount-col {{ text-align: right; }}
        .total-row {{ font-weight: bold; background: #f8fafc; }}
        .net-pay-banner {{ background: #ecfdf5; border: 2px solid #10b981; border-radius: 6px; padding: 15px; text-align: center; margin-top: 20px; }}
        .net-pay-banner h2 {{ margin: 0; color: #065f46; font-size: 22px; }}
        .footer {{ margin-top: 30px; display: flex; justify-content: space-between; font-size: 12px; color: #64748b; }}
        @media print {{
            .no-print {{ display: none; }}
            body {{ margin: 0; }}
        }}
    </style>
</head>
<body>
    <div class="payslip-box">
        <div class="no-print" style="text-align: right; margin-bottom: 10px;">
            <button onclick="window.print()" style="background: #0284c7; color: white; border: none; padding: 8px 16px; border-radius: 4px; cursor: pointer; font-weight: bold;">🖨️ Print / Save as PDF</button>
        </div>
        <div class="header">
            <h1>SHANMUGA HOSPITAL LTD</h1>
            <p>Salem, Tamil Nadu, India | Multi-Speciality Healthcare</p>
            <div class="payslip-title">PAYSLIP FOR THE MONTH OF {month}</div>
        </div>
        
        <div class="info-grid">
            <div class="info-item"><span>Employee ID:</span> <strong>{employee_id}</strong></div>
            <div class="info-item"><span>Employee Name:</span> <strong>{emp_name}</strong></div>
            <div class="info-item"><span>Department:</span> <strong>{dept}</strong></div>
            <div class="info-item"><span>Designation:</span> <strong>{desig}</strong></div>
            <div class="info-item"><span>Present Days:</span> <strong>{present_days}</strong></div>
            <div class="info-item"><span>LOP Days:</span> <strong>{lop_days}</strong></div>
            <div class="info-item"><span>Payment Mode:</span> <strong>{record.get('paymentMode', 'Bank Transfer')}</strong></div>
            <div class="info-item"><span>Status:</span> <strong style="color: #10b981;">{record.get('status', 'Processed')}</strong></div>
        </div>

        <div class="table-section">
            <div class="table-col">
                <table>
                    <thead>
                        <tr><th>Earnings</th><th class="amount-col">Amount (₹)</th></tr>
                    </thead>
                    <tbody>
                        <tr><td>Basic Salary</td><td class="amount-col">{basic:,.2f}</td></tr>
                        <tr><td>HRA</td><td class="amount-col">{hra:,.2f}</td></tr>
                        <tr><td>Allowances</td><td class="amount-col">{allowances:,.2f}</td></tr>
                        <tr><td>CL Encashment</td><td class="amount-col">{cl:,.2f}</td></tr>
                        <tr class="total-row"><td>Gross Earnings</td><td class="amount-col">{gross:,.2f}</td></tr>
                    </tbody>
                </table>
            </div>
            <div class="table-col">
                <table>
                    <thead>
                        <tr><th>Deductions</th><th class="amount-col">Amount (₹)</th></tr>
                    </thead>
                    <tbody>
                        <tr><td>PF Contribution</td><td class="amount-col">{pf:,.2f}</td></tr>
                        <tr><td>ESI Contribution</td><td class="amount-col">{esi:,.2f}</td></tr>
                        <tr><td>Professional Tax</td><td class="amount-col">{pt:,.2f}</td></tr>
                        <tr><td>Loss of Pay (LOP)</td><td class="amount-col">{lop:,.2f}</td></tr>
                        <tr><td>TDS Deduction</td><td class="amount-col">{tds:,.2f}</td></tr>
                        <tr><td>Mess / EB / Other</td><td class="amount-col">{(mess + other_ded):,.2f}</td></tr>
                        <tr class="total-row"><td>Total Deductions</td><td class="amount-col">{total_ded:,.2f}</td></tr>
                    </tbody>
                </table>
            </div>
        </div>

        <div class="net-pay-banner">
            <div>NET SALARY PAYABLE</div>
            <h2>₹{net:,.2f}</h2>
        </div>

        <div class="footer">
            <div>This is a computer generated document and does not require a physical signature.</div>
            <div>Generated on: {datetime.now().strftime('%d-%m-%Y')}</div>
        </div>
    </div>
</body>
</html>
"""
        return HttpResponse(html_content, content_type='text/html')

    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def employee_payslip_history(request, employee_id):
    """
    Endpoint for Mobile App: Return all monthly payslips for an employee.
    """
    try:
        from employees.views.common.utils import is_admin_user
        if not is_admin_user(request):
            requester_id = (
                request.headers.get('X-Employee-ID') or
                request.headers.get('auth-user-id') or
                request.headers.get('auth_user_id') or
                request.GET.get('auth_user_id') or
                ''
            ).strip()
            if not requester_id:
                auth_header = request.headers.get('Authorization') or request.META.get('HTTP_AUTHORIZATION')
                if auth_header:
                    from employees.token_utils import decode_employee_token
                    payload = decode_employee_token(auth_header)
                    if payload and payload.get('employee_id'):
                        requester_id = str(payload['employee_id']).strip()
            if not requester_id or requester_id != str(employee_id).strip():
                return Response({'error': 'Permission denied: You can only access your own payslip history.'}, status=status.HTTP_403_FORBIDDEN)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        
        records = list(payroll_col.find({'employeeId': str(employee_id)}).sort('month', -1))
        for r in records:
            r['_id'] = str(r['_id'])
            
        return Response({'employeeId': str(employee_id), 'payslips': records}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_late_hours_deductions_report(request):
    """
    Specialized report & deduction review endpoint for Late Hours (August 2026 New Formula).
    Query Params:
    - month: YYYY-MM (default: current month)
    - department: 'All' or specific department
    - search: string filter
    - filter: 'all' | 'has_late' | 'penalty_only' | 'grace_only'
    - export: 'csv'
    """
    try:
        target_month = request.GET.get('month') or datetime.now().strftime('%Y-%m')
        dept_param = request.GET.get('department')
        search_query = str(request.GET.get('search', '')).strip().lower()
        filter_type = request.GET.get('filter', 'all')
        export_csv = request.GET.get('export') == 'csv'

        from employees.views.common.utils import resolve_department_filter, get_inactive_employee_ids, get_request_user_hod_departments
        inactive_ids = get_inactive_employee_ids()
        is_hod, hod_assigned_depts = get_request_user_hod_departments(request)
        dept_ctx = resolve_department_filter(dept_param if dept_param and dept_param != 'All' else None)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        profiles_col = db['backend_diagnostics_profile']

        # 1. Fetch live or recorded payroll data (excluding inactive/disabled employees)
        records = [r for r in payroll_col.find({'month': target_month}) if str(r.get('employeeId', '')).strip() not in inactive_ids]

        # Scope strictly for HOD
        if is_hod:
            if hod_assigned_depts:
                hod_allowed_lower = {d.lower().strip() for d in hod_assigned_depts}
                records = [r for r in records if str(r.get('department') or '').strip().lower() in hod_allowed_lower]
            else:
                records = []

        # If no payroll records exist yet for this month, calculate on the fly using 26th-25th hospital cycle
        if not records:
            from employees.views.attendance_management.attendance_approval_views import get_period_dates
            target_month, from_date_str, to_date_str, period_key = get_period_dates(target_month, cycle='hospital')
            attendance_map, total_month_days = calculate_attendance_metrics_from_roster(
                target_month=target_month,
                treat_sp_as_present=True,
                from_date=from_date_str,
                to_date=to_date_str
            )
            # Fetch active profiles
            profile_query = {}
            if dept_ctx['is_filtered']:
                profile_query = dict(dept_ctx['mongo_query'])
            all_profiles = [p for p in profiles_col.find(profile_query) if str(p.get('employeeId', '')).strip() not in inactive_ids]

            records = []
            for p in all_profiles:
                emp_id = str(p.get('employeeId', '')).strip()
                if not emp_id:
                    continue
                att = attendance_map.get(emp_id, {})
                sal = compute_salary_components(p)
                gross = sal['grossSalary']

                daily_gross = (gross / total_month_days) if (total_month_days > 0 and gross > 0) else 0.0
                late_lop_days = att.get('late_lop_days', 0.0)
                late_ded = round(daily_gross * late_lop_days, 2) if late_lop_days > 0 else 0.0

                records.append({
                    'employeeId': emp_id,
                    'employeeName': p.get('employeeName', ''),
                    'department': p.get('department', 'General'),
                    'designation': p.get('designation', 'Employee'),
                    'grossSalary': gross,
                    'dailyGross': round(daily_gross, 2),
                    'totalMonthDays': total_month_days,
                    'presentDays': att.get('present_days', 0),
                    'lopDays': round(float(att.get('lop_days', 0.0) or 0) + float(late_lop_days or 0), 2),
                    'absentLopDays': att.get('lop_days', 0.0),
                    'lateLopDays': late_lop_days,
                    'lateLopInfo': att.get('late_lop_info', {}),
                    'lateMinutesList': att.get('late_minutes_list', []),
                    'lateEventsList': att.get('late_events_list', []),
                    'lateDeduction': late_ded,
                    'departmentStatus': 'Draft',
                    'status': 'Draft'
                })

        # Process and filter records
        filtered_records = []
        summary = {
            'totalEmployees': 0,
            'employeesWithLate': 0,
            'employeesWithPenalty': 0,
            'totalLateLopDays': 0.0,
            'totalLateDeductions': 0.0,
            'totalOccasions': 0,
            'totalHeavyLates': 0,
            'departments': {}
        }

        for r in records:
            eid = str(r.get('employeeId', '')).strip()
            if eid in inactive_ids:
                continue

            dept_name = str(r.get('department') or 'General').strip()
            if dept_ctx['is_filtered'] and not dept_ctx['is_match'](dept_name):
                continue

            emp_name = str(r.get('employeeName') or '').strip()
            desig = str(r.get('designation') or '').strip()

            if search_query:
                if search_query not in eid.lower() and search_query not in emp_name.lower() and search_query not in desig.lower():
                    continue

            late_lop_days = float(r.get('lateLopDays', 0) or 0)
            late_info = r.get('lateLopInfo', {}) or {}
            occ_count = late_info.get('occ_count', 0)
            occ_lop = float(late_info.get('occ_lop', 0) or 0)
            heavy_half = late_info.get('heavy_half_count', 0)
            heavy_full = late_info.get('heavy_full_count', 0)
            heavy_lop = float(late_info.get('heavy_lop', 0) or 0)
            gross = float(r.get('grossSalary', 0) or 0)
            total_days = int(r.get('totalMonthDays', 30) or 30)
            daily_rate = round(gross / total_days, 2) if (total_days > 0 and gross > 0) else 0.0
            late_ded = float(r.get('lateDeduction', 0) or 0)
            if late_ded == 0.0 and late_lop_days > 0:
                late_ded = round(daily_rate * late_lop_days, 2)

            total_late_events = occ_count + heavy_half + heavy_full

            # Apply Filter Type
            if filter_type == 'has_late' and total_late_events == 0:
                continue
            elif filter_type == 'penalty_only' and late_lop_days == 0:
                continue
            elif filter_type == 'grace_only' and (total_late_events == 0 or late_lop_days > 0):
                continue

            formatted_row = {
                'employeeId': eid,
                'employeeName': emp_name,
                'department': dept_name,
                'designation': desig,
                'grossSalary': gross,
                'dailyRate': daily_rate,
                'presentDays': r.get('presentDays', 0),
                'totalLopDays': r.get('lopDays', 0),
                'absentLopDays': r.get('absentLopDays', 0),
                'lateLopDays': late_lop_days,
                'lateDeduction': late_ded,
                'occCount': occ_count,
                'occLop': occ_lop,
                'heavyHalfCount': heavy_half,
                'heavyFullCount': heavy_full,
                'heavyLop': heavy_lop,
                'totalLateEvents': total_late_events,
                'lateEventsList': r.get('lateEventsList', []),
                'status': r.get('departmentStatus', r.get('status', 'Draft'))
            }
            filtered_records.append(formatted_row)

            # Accumulate Summary
            summary['totalEmployees'] += 1
            if total_late_events > 0:
                summary['employeesWithLate'] += 1
            if late_lop_days > 0:
                summary['employeesWithPenalty'] += 1
            summary['totalLateLopDays'] = round(summary['totalLateLopDays'] + late_lop_days, 2)
            summary['totalLateDeductions'] = round(summary['totalLateDeductions'] + late_ded, 2)
            summary['totalOccasions'] += occ_count
            summary['totalHeavyLates'] += (heavy_half + heavy_full)

            if dept_name not in summary['departments']:
                summary['departments'][dept_name] = {
                    'department': dept_name,
                    'employees': 0,
                    'withPenalty': 0,
                    'totalLateLop': 0.0,
                    'totalDeductions': 0.0
                }
            d_sum = summary['departments'][dept_name]
            d_sum['employees'] += 1
            if late_lop_days > 0:
                d_sum['withPenalty'] += 1
            d_sum['totalLateLop'] = round(d_sum['totalLateLop'] + late_lop_days, 2)
            d_sum['totalDeductions'] = round(d_sum['totalDeductions'] + late_ded, 2)

        summary['departmentsList'] = sorted(list(summary['departments'].values()), key=lambda x: x['totalDeductions'], reverse=True)

        from employees.views.common.utils import is_admin_user
        req_is_admin = is_admin_user(request)

        # Sanitize salary/deductions for non-admin / HOD users
        if not req_is_admin:
            for item in filtered_records:
                item['grossSalary'] = 0
                item['dailyRate'] = 0
                item['lateDeduction'] = 0
            summary['totalLateDeductions'] = 0.0
            for d in summary['departments'].values():
                d['totalDeductions'] = 0.0
            for d in summary.get('departmentsList', []):
                d['totalDeductions'] = 0.0

        # Handle CSV Export
        if export_csv:
            response = HttpResponse(content_type='text/csv; charset=utf-8')
            response['Content-Disposition'] = f'attachment; filename="Late_Hours_Deductions_{target_month}.csv"'
            writer = csv.writer(response)
            if req_is_admin:
                writer.writerow([
                    'S.No', 'Employee ID', 'Employee Name', 'Department', 'Designation',
                    'Monthly Gross (₹)', 'Daily Rate (₹)',
                    '11-30m Occasions', 'Occasion LOP (Days)',
                    '31-60m Lates (0.5d)', '>60m Lates (1.0d)', 'Heavy Late LOP (Days)',
                    'Total Late LOP (Days)', 'Late Deduction Amount (₹)', 'Status'
                ])
                for idx, item in enumerate(filtered_records, 1):
                    writer.writerow([
                        idx,
                        item['employeeId'],
                        item['employeeName'],
                        item['department'],
                        item['designation'],
                        item['grossSalary'],
                        item['dailyRate'],
                        item['occCount'],
                        item['occLop'],
                        item['heavyHalfCount'],
                        item['heavyFullCount'],
                        item['heavyLop'],
                        item['lateLopDays'],
                        item['lateDeduction'],
                        item['status']
                    ])
            else:
                writer.writerow([
                    'S.No', 'Employee ID', 'Employee Name', 'Department', 'Designation',
                    '11-30m Occasions', 'Occasion LOP (Days)',
                    '31-60m Lates (0.5d)', '>60m Lates (1.0d)', 'Heavy Late LOP (Days)',
                    'Total Late LOP (Days)', 'Status'
                ])
                for idx, item in enumerate(filtered_records, 1):
                    writer.writerow([
                        idx,
                        item['employeeId'],
                        item['employeeName'],
                        item['department'],
                        item['designation'],
                        item['occCount'],
                        item['occLop'],
                        item['heavyHalfCount'],
                        item['heavyFullCount'],
                        item['heavyLop'],
                        item['lateLopDays'],
                        item['status']
                    ])
            return response

        return Response({
            'month': target_month,
            'isHOD': is_hod,
            'assignedDepartments': hod_assigned_depts if is_hod else [],
            'summary': summary,
            'records': filtered_records
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in get_late_hours_deductions_report: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_employee_late_events_breakdown(request):
    """
    Returns the exact date-wise Roster Time Shortfall events for a specific employee and month.
    Used by the Late Hours Deductions Date-Breakdown Modal in frontend.
    """
    try:
        emp_id = str(request.GET.get('employee_id') or request.GET.get('employeeId') or '').strip()
        month_str = str(request.GET.get('month', '')).strip() or datetime.now().strftime('%Y-%m')

        if not emp_id:
            return Response({'error': 'employee_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        # 1. First check if stored in backend_diagnostics_payroll
        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        p_rec = payroll_col.find_one({'month': month_str, 'employeeId': emp_id})

        from employees.views.attendance_management.attendance_approval_views import get_period_dates
        month_str, from_date_str, to_date_str, _ = get_period_dates(month_str, cycle='hospital')

        late_events = []
        if p_rec and p_rec.get('lateEventsList'):
            late_events = p_rec.get('lateEventsList', [])
            total_month_days = int(p_rec.get('totalMonthDays', 30) or 30)
        else:
            # Calculate live from roster using 26th-25th hospital cycle
            metrics, total_month_days = calculate_attendance_metrics_from_roster(
                target_month=month_str,
                employee_ids=[emp_id],
                treat_sp_as_present=True,
                from_date=from_date_str,
                to_date=to_date_str
            )
            emp_metric = metrics.get(emp_id, {})
            late_events = emp_metric.get('late_events_list', [])

        # Fetch profile info for rich modal header
        profiles_col = db['backend_diagnostics_profile']
        profile = profiles_col.find_one({'employeeId': emp_id}) or {}

        gross = float(p_rec.get('grossSalary', 0)) if p_rec else 0.0
        daily_rate = round(float(p_rec.get('grossSalary', 0) / total_month_days), 2) if (p_rec and p_rec.get('grossSalary') and total_month_days > 0) else 0.0
        late_lop_days = float(p_rec.get('lateLopDays', 0)) if p_rec else 0.0
        late_deduction = float(p_rec.get('lateDeduction', 0)) if p_rec else 0.0
        late_lop_info = p_rec.get('lateLopInfo', {}) if p_rec else {}

        if not p_rec:
            sal = compute_salary_components(profile)
            gross = sal['grossSalary']
            daily_rate = round(gross / total_month_days, 2) if (gross > 0 and total_month_days > 0) else 0.0

        active_perms = list(db['backend_diagnostics_permissions'].find({
            'employeeId': emp_id,
            'status': {'$nin': ['Rejected', 'Cancelled']},
            '$or': [
                {'month': month_str},
                {'date': {'$gte': from_date_str, '$lte': to_date_str}}
            ]
        }))

        return Response({
            'employeeId': emp_id,
            'employeeName': profile.get('employeeName') or (p_rec.get('employeeName') if p_rec else 'N/A'),
            'department': profile.get('department') or (p_rec.get('department') if p_rec else 'General'),
            'designation': profile.get('designation') or (p_rec.get('designation') if p_rec else 'Employee'),
            'month': month_str,
            'grossSalary': round(base_gross, 2),
            'dailyRate': round(daily_rate, 2),
            'lateLopDays': late_lop_days,
            'lateDeduction': late_deduction,
            'lateLopInfo': late_lop_info,
            'totalEvents': len(late_events),
            'events': late_events,
            'permissionsUsed': len(active_perms),
            'permissionsRemaining': max(0, 2 - len(active_perms))
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in get_employee_late_events_breakdown: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def apply_employee_permission(request):
    """
    Applies a 1-hour Permission to an employee for a specific shortfall date.
    Policy:
    - Monthly max: 2 hours per employee (2 occasions x 1 hour).
    - Session max: 1 hour per day/occasion.
    - Authorized: HOD (for assigned departments) or Admin.
    - Effect: Deducts 60 mins from shortfall, automatically recalculates Late LOP & deduction.
    """
    try:
        emp_id = str(request.data.get('employee_id') or request.data.get('employeeId', '')).strip()
        date_str = str(request.data.get('date', '')).strip()
        month_str = str(request.data.get('month', '')).strip()
        reason = str(request.data.get('reason', '')).strip()
        duration_hours = float(request.data.get('duration_hours', 1.0) or 1.0)

        if not emp_id or not date_str:
            return Response({'error': 'employee_id and date are required.'}, status=status.HTTP_400_BAD_REQUEST)

        if not reason:
            return Response({'error': 'Reason for permission is mandatory.'}, status=status.HTTP_400_BAD_REQUEST)

        # Enforce 1-hour max per occasion
        if duration_hours > 1.0:
            return Response({'error': 'Permission limit exceeded: Maximum 1 hour per occasion is allowed.'}, status=status.HTTP_400_BAD_REQUEST)

        if not month_str:
            month_str = date_str[:7]

        # Authenticate & check HOD role/scoping
        from employees.views.common.utils import get_request_user_hod_departments
        is_hod, hod_assigned_depts = get_request_user_hod_departments(request)

        db = get_mongo_db()
        profiles_col = db['backend_diagnostics_profile']
        profile = profiles_col.find_one({'employeeId': emp_id}) or {}
        emp_dept = profile.get('department') or 'General'
        emp_name = profile.get('employeeName') or emp_id

        if is_hod and hod_assigned_depts:
            hod_allowed_lower = {d.lower().strip() for d in hod_assigned_depts}
            if emp_dept.lower().strip() not in hod_allowed_lower:
                return Response({'error': f'Permission denied: Employee {emp_id} belongs to {emp_dept}, which is outside your assigned departments.'}, status=status.HTTP_403_FORBIDDEN)

        perm_col = db['backend_diagnostics_permissions']

        # 1. Check if active permission already exists for this employee on this date
        existing_on_date = perm_col.find_one({
            'employeeId': emp_id,
            'date': date_str,
            'status': {'$nin': ['Rejected', 'Cancelled']}
        })
        if existing_on_date:
            return Response({'error': f'Permission already granted for {emp_name} on {date_str}. (Max 1 hour per day).'}, status=status.HTTP_400_BAD_REQUEST)

        # Resolve 26th-25th hospital cycle for quota & recalculation
        from employees.views.attendance_management.attendance_approval_views import get_period_dates
        month_str, from_date_str, to_date_str, _ = get_period_dates(month_str, cycle='hospital')

        # 2. Check monthly quota: maximum 2 occasions (2 hours) per cycle/month
        month_perms = list(perm_col.find({
            'employeeId': emp_id,
            'status': {'$nin': ['Rejected', 'Cancelled']},
            '$or': [
                {'month': month_str},
                {'date': {'$gte': from_date_str, '$lte': to_date_str}}
            ]
        }))
        if len(month_perms) >= 2:
            return Response({'error': f'Monthly limit reached: {emp_name} has already used all 2 hours of permission for {month_str}.'}, status=status.HTTP_400_BAD_REQUEST)

        user_name = request.data.get('approvedBy') or getattr(request.user, 'username', None) or ('HOD' if is_hod else 'Admin')

        perm_doc = {
            'employeeId': emp_id,
            'employeeName': emp_name,
            'department': emp_dept,
            'month': month_str,
            'date': date_str,
            'durationHours': 1.0,
            'durationMins': 60,
            'duration_hours': 1.0,
            'duration_mins': 60,
            'status': 'Approved',
            'reason': reason,
            'approvedBy': user_name,
            'approvedRole': 'HOD' if is_hod else 'ADMIN',
            'createdAt': datetime.utcnow()
        }
        res = perm_col.insert_one(perm_doc)

        # Recalculate attendance metrics with updated permissions using 26th-25th hospital cycle
        metrics, total_month_days = calculate_attendance_metrics_from_roster(
            target_month=month_str,
            employee_ids=[emp_id],
            treat_sp_as_present=True,
            from_date=from_date_str,
            to_date=to_date_str
        )
        emp_metric = metrics.get(emp_id, {})
        new_late_lop = emp_metric.get('late_lop_days', 0.0)
        new_events = emp_metric.get('late_events_list', [])

        # Update backend_diagnostics_payroll record if exists
        payroll_col = db['backend_diagnostics_payroll']
        p_rec = payroll_col.find_one({'month': month_str, 'employeeId': emp_id})
        updated_deduction = 0.0
        if p_rec:
            gross = float(p_rec.get('grossSalary', 0) or 0)
            m_days = int(p_rec.get('totalMonthDays', total_month_days) or total_month_days or 30)
            daily_gross = (gross / m_days) if (m_days > 0 and gross > 0) else 0.0
            updated_deduction = round(daily_gross * new_late_lop, 2)
            absent_lop = float(p_rec.get('absentLopDays', 0) or 0)
            total_lop = round(absent_lop + new_late_lop, 2)
            absent_lop_ded = round(daily_gross * absent_lop, 2)
            total_pay_days = max(0.0, round(float(m_days) - total_lop, 2))
            earned_gross = round((gross / float(m_days)) * total_pay_days, 2) if (m_days > 0 and gross > 0) else 0.0
            fixed_pf_wage = float(p_rec.get('fixedPfWage', 0) or 0)
            earned_pf_wage = round((fixed_pf_wage / float(m_days)) * total_pay_days, 2) if (m_days > 0 and p_rec.get('pfApplicable') and fixed_pf_wage > 0) else 0.0
            pf_ee = float(round(earned_pf_wage * 0.12)) if p_rec.get('pfApplicable') else float(p_rec.get('pf', 0) or 0)
            fixed_esi_wage = float(p_rec.get('fixedEsiWage', 0) or 0)
            earned_esi_wage = round((fixed_esi_wage / float(m_days)) * total_pay_days, 2) if (m_days > 0 and p_rec.get('esiApplicable') and fixed_esi_wage > 0) else 0.0
            esi_ee = float(round(earned_esi_wage * 0.0075)) if p_rec.get('esiApplicable') else float(p_rec.get('esi', 0) or 0)

            p_rec['totalPayDays'] = total_pay_days
            p_rec['earnedGrossSalary'] = earned_gross
            p_rec['earnedPfWage'] = earned_pf_wage
            p_rec['pf'] = pf_ee
            p_rec['earnedEsiWage'] = earned_esi_wage
            p_rec['esi'] = esi_ee
            p_rec['lateLopDays'] = new_late_lop
            p_rec['lateDeduction'] = updated_deduction
            p_rec['lateEventsList'] = new_events
            p_rec['lateLopInfo'] = emp_metric.get('late_lop_info', {})
            p_rec['lopDays'] = total_lop
            p_rec['lopDeduction'] = absent_lop_ded
            total_deductions, net_salary = recalculate_payroll_totals(p_rec)

            payroll_col.update_one(
                {'_id': p_rec['_id']},
                {'$set': {
                    'totalPayDays': total_pay_days,
                    'earnedGrossSalary': earned_gross,
                    'earnedPfWage': earned_pf_wage,
                    'pf': pf_ee,
                    'earnedEsiWage': earned_esi_wage,
                    'esi': esi_ee,
                    'lateLopDays': new_late_lop,
                    'lateDeduction': updated_deduction,
                    'lateEventsList': new_events,
                    'lateLopInfo': emp_metric.get('late_lop_info', {}),
                    'lopDays': total_lop,
                    'lopDeduction': absent_lop_ded,
                    'totalFixedDeductions': p_rec.get('totalFixedDeductions', 0),
                    'totalVariableDeductions': p_rec.get('totalVariableDeductions', 0),
                    'totalDeductions': total_deductions,
                    'netSalary': net_salary,
                    'hasHodEdits': True if is_hod else p_rec.get('hasHodEdits', False),
                    'updatedAt': datetime.utcnow()
                }}
            )

        return Response({
            'message': f'1-Hour Permission granted successfully for {emp_name} on {date_str}.',
            'permissionId': str(res.inserted_id),
            'employeeId': emp_id,
            'date': date_str,
            'lateLopDays': new_late_lop,
            'lateDeduction': updated_deduction,
            'permissionsUsed': len(month_perms) + 1,
            'permissionsRemaining': max(0, 2 - (len(month_perms) + 1)),
            'events': new_events
        }, status=status.HTTP_201_CREATED)

    except Exception as e:
        logger.error(f"Error in apply_employee_permission: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def revoke_employee_permission(request):
    """
    Revokes a previously granted 1-hour Permission and recalculates late hours LOP.
    """
    try:
        emp_id = str(request.data.get('employee_id') or request.data.get('employeeId', '')).strip()
        date_str = str(request.data.get('date', '')).strip()
        month_str = str(request.data.get('month', '')).strip() or date_str[:7]

        if not emp_id or not date_str:
            return Response({'error': 'employee_id and date are required.'}, status=status.HTTP_400_BAD_REQUEST)

        db = get_mongo_db()
        perm_col = db['backend_diagnostics_permissions']
        del_res = perm_col.delete_one({'employeeId': emp_id, 'date': date_str})

        from employees.views.attendance_management.attendance_approval_views import get_period_dates
        month_str, from_date_str, to_date_str, _ = get_period_dates(month_str, cycle='hospital')

        # Recalculate attendance metrics without that permission using 26th-25th hospital cycle
        metrics, total_month_days = calculate_attendance_metrics_from_roster(
            target_month=month_str,
            employee_ids=[emp_id],
            treat_sp_as_present=True,
            from_date=from_date_str,
            to_date=to_date_str
        )
        emp_metric = metrics.get(emp_id, {})
        new_late_lop = emp_metric.get('late_lop_days', 0.0)
        new_events = emp_metric.get('late_events_list', [])

        payroll_col = db['backend_diagnostics_payroll']
        p_rec = payroll_col.find_one({'month': month_str, 'employeeId': emp_id})
        updated_deduction = 0.0
        if p_rec:
            gross = float(p_rec.get('grossSalary', 0) or 0)
            m_days = int(p_rec.get('totalMonthDays', total_month_days) or total_month_days or 30)
            daily_gross = (gross / m_days) if (m_days > 0 and gross > 0) else 0.0
            updated_deduction = round(daily_gross * new_late_lop, 2)
            absent_lop = float(p_rec.get('absentLopDays', 0) or 0)
            total_lop = round(absent_lop + new_late_lop, 2)
            absent_lop_ded = round(daily_gross * absent_lop, 2)

            p_rec['lateLopDays'] = new_late_lop
            p_rec['lateDeduction'] = updated_deduction
            p_rec['lateEventsList'] = new_events
            p_rec['lateLopInfo'] = emp_metric.get('late_lop_info', {})
            p_rec['lopDays'] = total_lop
            p_rec['lopDeduction'] = absent_lop_ded
            total_deductions, net_salary = recalculate_payroll_totals(p_rec)

            payroll_col.update_one(
                {'_id': p_rec['_id']},
                {'$set': {
                    'lateLopDays': new_late_lop,
                    'lateDeduction': updated_deduction,
                    'lateEventsList': new_events,
                    'lateLopInfo': emp_metric.get('late_lop_info', {}),
                    'lopDays': total_lop,
                    'lopDeduction': absent_lop_ded,
                    'totalDeductions': total_deductions,
                    'netSalary': net_salary,
                    'updatedAt': datetime.utcnow()
                }}
            )

        month_perms = list(perm_col.find({
            'employeeId': emp_id,
            'status': {'$nin': ['Rejected', 'Cancelled']},
            '$or': [
                {'month': month_str},
                {'date': {'$gte': from_date_str, '$lte': to_date_str}}
            ]
        }))

        return Response({
            'message': f'Permission revoked for employee {emp_id} on {date_str}.',
            'deletedCount': del_res.deleted_count,
            'lateLopDays': new_late_lop,
            'lateDeduction': updated_deduction,
            'permissionsUsed': len(month_perms),
            'permissionsRemaining': max(0, 2 - len(month_perms)),
            'events': new_events
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in revoke_employee_permission: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_employee_monthly_permissions(request):
    """
    Returns the permissions granted to an employee in a given month.
    """
    try:
        emp_id = str(request.GET.get('employee_id') or request.GET.get('employeeId') or '').strip()
        month_str = str(request.GET.get('month', '')).strip() or datetime.now().strftime('%Y-%m')

        if not emp_id:
            return Response({'error': 'employee_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        db = get_mongo_db()
        perm_col = db['backend_diagnostics_permissions']
        from employees.views.attendance_management.attendance_approval_views import get_period_dates
        month_str, from_date_str, to_date_str, _ = get_period_dates(month_str, cycle='hospital')
        perms = list(perm_col.find({
            'employeeId': emp_id,
            'status': {'$nin': ['Rejected', 'Cancelled']},
            '$or': [
                {'month': month_str},
                {'date': {'$gte': from_date_str, '$lte': to_date_str}}
            ]
        }))

        perm_count = len(perms)
        perm_hours = sum(float(p.get('durationHours') or p.get('duration_hours') or 1.0) for p in perms)

        return Response({
            'employeeId': emp_id,
            'month': month_str,
            'permissionsUsed': perm_count,
            'permissionsUsedHours': perm_hours,
            'permissionsRemaining': max(0, 2 - perm_count),
            'permissionsRemainingHours': max(0.0, 2.0 - perm_hours),
            'permissions': [{
                'id': str(p.get('_id')),
                'date': p.get('date'),
                'durationHours': p.get('durationHours', 1.0),
                'reason': p.get('reason'),
                'approvedBy': p.get('approvedBy'),
                'approvedRole': p.get('approvedRole')
            } for p in perms]
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in get_employee_monthly_permissions: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def manual_deduction_action(request):
    """
    Allows Admin to manually add, adjust, or override a deduction for an employee.
    Used on the Deductions page for exceptional deductions, fine penalties, or custom adjustments.
    """
    try:
        emp_id = str(request.data.get('employee_id') or request.data.get('employeeId', '')).strip()
        month_str = str(request.data.get('month', '')).strip() or datetime.now().strftime('%Y-%m')
        amount = float(request.data.get('amount', 0) or 0)
        deduction_type = str(request.data.get('deduction_type', 'Manual Penalty')).strip()
        reason = str(request.data.get('reason', '')).strip()
        admin_name = str(request.data.get('admin_name') or getattr(request.user, 'username', 'Admin')).strip()

        if not emp_id:
            return Response({'error': 'employee_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if not reason:
            return Response({'error': 'Reason / remarks are mandatory for manual deduction.'}, status=status.HTTP_400_BAD_REQUEST)

        db = get_mongo_db()
        payroll_col = db['backend_diagnostics_payroll']
        profiles_col = db['backend_diagnostics_profile']

        p_rec = payroll_col.find_one({'month': month_str, 'employeeId': emp_id})
        if not p_rec:
            profile = profiles_col.find_one({'employeeId': emp_id}) or {}
            salary_info = profile.get('salaryDetails', {}) or {}
            gross = float(salary_info.get('grossSalary', 0) or 0)
            p_rec = {
                'employeeId': emp_id,
                'employeeName': profile.get('employeeName', emp_id),
                'department': profile.get('department', 'General'),
                'designation': profile.get('designation', 'Employee'),
                'month': month_str,
                'grossSalary': gross,
                'presentDays': 30,
                'lopDays': 0,
                'pfDeduction': 0,
                'esiDeduction': 0,
                'professionalTax': 0,
                'lopDeduction': 0,
                'status': 'Draft',
                'createdAt': datetime.utcnow()
            }
            payroll_col.insert_one(p_rec)
            p_rec = payroll_col.find_one({'month': month_str, 'employeeId': emp_id})

        p_rec['manualDeduction'] = amount
        total_deductions, net_salary = recalculate_payroll_totals(p_rec)

        payroll_col.update_one(
            {'_id': p_rec['_id']},
            {'$set': {
                'manualDeduction': amount,
                'manualDeductionType': deduction_type,
                'manualDeductionReason': reason,
                'manualDeductionBy': admin_name,
                'manualDeductionAt': datetime.utcnow(),
                'totalDeductions': total_deductions,
                'netSalary': net_salary,
                'updatedAt': datetime.utcnow()
            }}
        )

        return Response({
            'message': f'Manual deduction of ₹{amount:,.2f} recorded for {p_rec.get("employeeName", emp_id)}.',
            'employeeId': emp_id,
            'manualDeduction': amount,
            'manualDeductionType': deduction_type,
            'totalDeductions': total_deductions,
            'netSalary': net_salary
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error in manual_deduction_action: {str(e)}")
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)



