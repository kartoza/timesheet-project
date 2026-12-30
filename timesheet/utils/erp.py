import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from collections import OrderedDict, defaultdict
from urllib.parse import quote
import requests
from django.utils.dateparse import parse_date
from preferences import preferences
import logging
import calendar
from django.conf import settings
from django.db.models import Sum, Q
from django.db import transaction
from django.db.utils import OperationalError

from django.utils import timezone
from django.contrib.auth import get_user_model
from schedule.api_views.schedule import (
    calculate_remaining_task_days, update_previous_schedules,
    update_subsequent_schedules, _naive
)
from schedule.models import Schedule
from timesheet.enums.doctype import DocType
from timesheet.models import Timelog, Project, Task, Activity
from timesheet.models.department import Department
from pmo_dashboard.models import BusinessUnit, ContractTracker, Issue, SupportContactMapping
from timesheet.models.project_member import ProjectMember
from timesheet.models.profile import get_country_code_from_timezone
from timesheet.models.user_project import UserProject
from timesheet.serializers.timesheet import TimelogSerializerERP
from timesheet.utils.erpnext_oauth import get_valid_oauth_token
from timesheet.utils.time import convert_erp_time_to_local
from timesheet.utils.timelogs import format_erp_description

logger = logging.getLogger(__name__)

# (connect, read) seconds. Without this a stalled ERPNext connection holds the
# worker open indefinitely rather than failing and freeing it.
ERP_TIMEOUT = (5, 30)


class ProjectsNotFound(Exception):
    "Raised when projects are not found in erpnext"
    pass


class ERPSyncError(Exception):
    """Raised when an ERPNext API call returns an HTTP error."""
    pass


class ERPAuthError(ERPSyncError):
    """401 - credentials invalid or expired."""
    pass


class ERPPermissionError(ERPSyncError):
    """403 - permission denied."""
    pass


class ERPServerError(ERPSyncError):
    """5xx - ERPNext server error."""
    pass


def erp_http_error(status_code: int) -> ERPSyncError:
    if status_code == 401:
        return ERPAuthError('ERPNext credentials are invalid or expired.')
    if status_code == 403:
        return ERPPermissionError('Permission denied in ERPNext. Check user permissions.')
    if status_code == 404:
        return ERPSyncError('Resource not found in ERPNext.')
    return ERPServerError(f'ERPNext returned an error (HTTP {status_code}).')


def get_admin_token_kwargs() -> dict:
    """Return get_erp_data token kwargs using the configured ERP admin user.

    Checks preferences.erp_admin_user first, falls back to the first superuser,
    then falls back to the admin_token API key.
    """
    prefs = preferences.TimesheetPreferences
    admin_user = prefs.erp_admin_user
    if admin_user is None:
        admin_user = get_user_model().objects.filter(is_superuser=True).order_by('id').first()
    if admin_user:
        oauth = get_valid_oauth_token(admin_user)
        if oauth:
            return {'bearer_token': oauth}
    return {'erpnext_token': prefs.admin_token}


def get_auth_headers(user=None, erpnext_token=None, bearer_token=None):
    """Return auth headers for ERPNext API calls.

    Prefers OAuth Bearer token if available, falls back to API key token.
    """
    if bearer_token:
        return {'Authorization': f'Bearer {bearer_token}'}
    if user:
        oauth_token = get_valid_oauth_token(user)
        if oauth_token:
            return {'Authorization': f'Bearer {oauth_token}'}
        else:
            user_token = user.profile.token
            if user_token:
                return {'Authorization': f'token {user_token}'}

    if not erpnext_token:
        erpnext_token = settings.ERPNEXT_TOKEN
    return {'Authorization': f'token {erpnext_token}'}


def has_erp_credentials(user) -> bool:
    """Whether the user can act in ERPNext as themselves.

    Without this, get_auth_headers falls back to the shared ERPNEXT_TOKEN.
    """
    return bool(get_valid_oauth_token(user) or user.profile.token)


def retry_operation(func):
    """Decorator: retry up to 5 times on SQLite 'database is locked' errors."""
    def wrapper(*args, **kwargs):
        attempts = 5
        while attempts > 0:
            try:
                return func(*args, **kwargs)
            except OperationalError as e:
                if 'database is locked' in str(e) and attempts > 1:
                    time.sleep(1)
                    attempts -= 1
                else:
                    raise
    return wrapper


def check_erp_project_access(user) -> None:
    """Probe ERPNext with a minimal request to verify the user can read Projects.

    Raises ERPAuthError, ERPPermissionError, or ERPSyncError on failure.
    """
    if not has_erp_credentials(user):
        raise ERPAuthError('No ERPNext credentials for this user.')
    url = (
        f'{settings.ERPNEXT_SITE_LOCATION}/api/resource/Project'
        '?limit_page_length=1&fields=["name"]'
    )
    headers = get_auth_headers(user=user)
    try:
        response = requests.get(url, headers=headers, timeout=10)
    except requests.exceptions.ConnectionError:
        raise ERPSyncError('Cannot connect to ERPNext.')
    except requests.exceptions.Timeout:
        raise ERPSyncError('ERPNext request timed out.')
    if response.status_code != 200:
        raise erp_http_error(response.status_code)


def get_erp_data(doctype: DocType, erpnext_token: str = None, filters: str = '', doctype_value: str = '', user=None, bearer_token: str = None, parent: DocType = None) -> list:
    """Fetch a list (or single doc) from ERPNext REST API.

    Pass `parent` when `doctype` is a child-table doctype (e.g. Sales Order Item) -
    Frappe requires the owning parent doctype to check permissions on child records.
    """
    path = f'resource/{quote(doctype.value)}/{quote(doctype_value)}'.rstrip('/')
    url = f'{settings.ERPNEXT_SITE_LOCATION}/api/{path}?limit_page_length=None&fields=["*"]'
    if filters:
        url += '&filters=' + filters
    if parent:
        url += '&parent=' + quote(parent.value)
    headers = get_auth_headers(user=user, erpnext_token=erpnext_token, bearer_token=bearer_token)
    try:
        response = requests.request(
            'GET', url, headers=headers, timeout=ERP_TIMEOUT)
    except requests.exceptions.ConnectionError:
        raise ERPSyncError('Cannot connect to ERPNext.')
    except requests.exceptions.Timeout:
        raise ERPSyncError('ERPNext request timed out.')
    if response.status_code != 200:
        logger.error(response.content)
        raise erp_http_error(response.status_code)

    response_data = response.json()
    if 'data' not in response_data:
        logger.error('Data not found')
        return []
    return response_data['data']


def get_erp_project_detail(project_name: str, user=None) -> dict:
    """Fetch full project doc including child tables (e.g. project_team_members) by name.

    Raises ERPPermissionError if the user lacks access to this project's detail.
    Returns {} if the project is not found or another non-permission error occurs.
    """
    url = f'{settings.ERPNEXT_SITE_LOCATION}/api/resource/Project/{quote(project_name)}?fields=["*"]'
    headers = get_auth_headers(user=user)
    response = requests.get(url, headers=headers)
    if response.status_code == 403:
        logger.warning(f'Permission denied fetching project detail for {project_name} - skipping member sync')
        raise ERPPermissionError(f'Permission denied for project: {project_name}')
    if response.status_code != 200:
        logger.error(f'Failed to fetch project detail for {project_name}: {response.content}')
        return {}
    logger.warning(f'Successfully fetched project detail for {project_name}')
    return response.json().get('data', {})


def generate_api_secret(user: get_user_model()):
    """Generate and store a fresh ERPNext API secret for the user via the admin token."""
    url = (
        f'{settings.ERPNEXT_SITE_LOCATION}/api/'
        f'method/frappe.core.doctype.user.user.generate_keys?user='
    )
    token = preferences.TimesheetPreferences.admin_token
    headers = {
        'Authorization': 'token {}'.format(token)
    }
    response = requests.post(
        url + user.email,
        headers=headers
    )
    if response.status_code == 200:
        response_data = response.json()
        if 'message' in response_data:
            user.profile.api_secret = response_data['message']['api_secret']
            user.profile.save()


@retry_operation
def pull_holiday_list(user):
    with transaction.atomic():
        public_holidays = []
        logger.warning(f'pull_holiday_list for {user.username}')

        employee_id = getattr(user.profile, 'employee_id', None)
        if not employee_id:
            pull_user_data_from_erp(user)
            employee_id = getattr(user.profile, 'employee_id', None)
        if not employee_id:
            logger.warning(f'pull_holiday_list: no employee_id for {user.username}, skipping')
            return

        employee_docs = get_erp_data(
            DocType.EMPLOYEE,
            preferences.TimesheetPreferences.admin_token,
            f'[["name", "=", "{employee_id}"]]',
            user=user
        )
        if not employee_docs:
            employee_docs = get_erp_data(
                DocType.EMPLOYEE,
                preferences.TimesheetPreferences.admin_token,
                f'[["employee", "=", "{employee_id}"]]',
                user=user
            )

        holiday_list_name = None
        if employee_docs:
            emp = employee_docs[0]
            holiday_list_name = emp.get('holiday_list')

        if not holiday_list_name:
            country_code = get_country_code_from_timezone(user.profile.timezone)
            if not country_code:
                logger.warning(f'pull_holiday_list: no country code for timezone {user.profile.timezone} ({user.username}), skipping')
                return
            holiday_list = get_erp_data(
                DocType.HOLIDAY_LIST,
                preferences.TimesheetPreferences.admin_token,
                f'[["country", "=", "{country_code}"]]',
                user=user
            )
            if len(holiday_list) == 0:
                holiday_list = get_erp_data(
                    DocType.HOLIDAY_LIST,
                    preferences.TimesheetPreferences.admin_token,
                    f'[["custom_country_code", "=", "{country_code}"]]',
                    user=user
                )
            if len(holiday_list) > 0:
                if len(holiday_list) > 1:
                    holiday_data = next(
                        (item for item in holiday_list if user.first_name.lower() in str(item.get('name','')).lower()),
                        None
                    )
                    if holiday_data:
                        holiday_list_name = holiday_data['name']
                    else:
                        holiday_list_name = holiday_list[0]['name']
                else:
                    holiday_list_name = holiday_list[0]['name']
            else:
                logger.warning(f'pull_holiday_list: no holiday list found for country {country_code} ({user.username}), skipping')
                return

        current_year = datetime.now().year
        first_day_of_current_year = f"{current_year}-01-01"

        holidays_doc = None
        if holiday_list_name:
            holidays_doc = get_erp_data(
                DocType.HOLIDAY_LIST,
                preferences.TimesheetPreferences.admin_token,
                doctype_value=holiday_list_name,
                user=user
            )

        if isinstance(holidays_doc, dict) and 'holidays' in holidays_doc:
            for holiday in holidays_doc['holidays']:
                if (
                    holiday['description'] not in ['Saturday', 'Sunday'] and
                    parse_date(holiday['holiday_date']) >= parse_date(first_day_of_current_year)
                ):
                    public_holidays.append(holiday)

        if len(public_holidays) == 0:
            logger.warning(f'pull_holiday_list: no public holidays found in "{holiday_list_name}" for {user.username}, skipping')
            return

        activity, _ = Activity.objects.get_or_create(
            name='Public holiday'
        )

        user_public_holidays = Schedule.objects.filter(
            activity__name__icontains='Public holiday',
            user=user
        )
        user_public_holidays.delete()

        for leave in public_holidays:
            Schedule.objects.update_or_create(
                erp_id=leave['description'],
                user=user,
                activity=activity,
                start_time=leave['holiday_date'],
                end_time=leave['holiday_date'],
                defaults={
                    'notes': leave['description']
                }
            )
            leave = Schedule.objects.filter(
                erp_id=leave['description'],
                start_time=leave['holiday_date'],
                end_time=leave['holiday_date'],
                user=user
            )
            if leave.count() > 1:
                leave.exclude(
                    id=leave.last().id
                ).delete()


def generate_api_key(user: get_user_model()):
    """Fetch and store the ERPNext API key for the user, then generate an API secret."""
    users = get_erp_data(
        DocType.USER, preferences.TimesheetPreferences.admin_token,
        f'[["email", "=", "{user.email}"]]'
    )
    api_key_found = False
    if len(users) > 0:
        erp_user = users[0]
        user.profile.api_key = erp_user['api_key']
        user.profile.save()
        api_key_found = True

    generate_api_secret(user)
    if not api_key_found:
        users = get_erp_data(
            DocType.USER, preferences.TimesheetPreferences.admin_token,
            f'[["email", "=", "{user.email}"]]'
        )
        if len(users) > 0:
            erp_user = users[0]
            user.profile.api_key = erp_user['api_key']
            user.profile.save()


def pull_department_from_erp(user=None):
    """Sync ERPNext departments into local Department model and Django Groups."""
    from django.contrib.auth.models import Group
    departments = get_erp_data(DocType.DEPARTMENT, user=user)
    for dept in departments:
        if dept.get('disabled'):
            continue
        erp_id = dept.get('name', '')
        dept_name = dept.get('department_name', erp_id)
        if not erp_id or dept_name == 'All Departments':
            continue

        group, _ = Group.objects.get_or_create(name=dept_name)
        Department.objects.update_or_create(
            erp_id=erp_id,
            defaults={'name': dept_name, 'group': group}
        )


def pull_user_data_from_erp(user: get_user_model()):
    """Sync employee name, ID, and department from ERPNext into the user's local profile."""

    user_oauth = get_valid_oauth_token(user)
    if user_oauth:
        token_kwargs = {'bearer_token': user_oauth}
    elif user.profile.token:
        token_kwargs = {'erpnext_token': user.profile.token}
    else:
        token_kwargs = get_admin_token_kwargs()

    employee = get_erp_data(
        DocType.EMPLOYEE,
        filters=f'[["company_email", "=", "{user.email}"]]',
        user=user,
        **token_kwargs
    )
    if len(employee) > 0:
        employee_data = employee[0]
        user.profile.employee_name = employee_data['employee_name']
        user.profile.employee_id = employee_data['employee']

        dept_erp_id = employee_data.get('department', '')
        if dept_erp_id:
            try:
                department = Department.objects.get(erp_id=dept_erp_id)
                user.profile.department = department
                if department.group:
                    user.groups.add(department.group)
            except Department.DoesNotExist:
                pass

        user.profile.save()

        user.first_name = employee_data['first_name']
        user.last_name = employee_data['last_name']
        user.save()


def _user_by_email(email: str):
    """Return the local User for the given email, creating a stub account if needed."""
    if not email:
        return None
    email = email.lower()
    user, _ = get_user_model().objects.get_or_create(
        email=email,
        defaults={'username': email}
    )
    return user


@retry_operation
def pull_project_members_from_erp(user: get_user_model(), project_names: list = None):
    """Sync ERPNext project team members into the local ProjectMember model.

    If project_names is given, syncs only those projects in parallel (no stale detection).
    If project_names is None (default), syncs all projects in parallel and removes stale ones.
    """
    is_subset = project_names is not None

    if is_subset:
        projects = list(Project.objects.filter(name__in=project_names))
    else:
        projects = list(Project.objects.all())

    if not projects:
        return

    project_members_map = {}
    stale_project_names = []

    # Unfortunately, we cannot fetch all project members at once.
    # Fetch each project individually in parallel to get project_team_members
    _PERMISSION_DENIED = object()

    def fetch_members(p_name):
        try:
            detail = get_erp_project_detail(p_name, user=user)
        except ERPPermissionError:
            return (p_name, _PERMISSION_DENIED)
        return (
            p_name,
            {
                'members': detail.get('project_team_members', []),
                'project_lead': detail.get('project_lead', '').lower(),
                'found': bool(detail),
            },
        )

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {executor.submit(fetch_members, p.name): p.name for p in projects}
        for future in as_completed(futures):
            name, result = future.result()
            if result is _PERMISSION_DENIED:
                # User lacks access to this project's detail — leave existing members intact
                continue
            if not result['found']:
                if is_subset:
                    Project.objects.filter(name=name).update(is_active=False)
                else:
                    stale_project_names.append(name)
                continue
            project_members_map[name] = result

    if not is_subset and stale_project_names:
        stale_with_unsubmitted = Project.objects.filter(
            name__in=stale_project_names,
            timelog__submitted=False
        ).distinct().values_list('name', flat=True)
        stale_with_unsubmitted = list(stale_with_unsubmitted)

        safe_to_delete = [n for n in stale_project_names if n not in stale_with_unsubmitted]

        if stale_with_unsubmitted:
            logger.warning(
                f'Stale project(s) with unsubmitted timelogs — marking inactive instead of deleting: '
                f'{stale_with_unsubmitted}'
            )
            Project.objects.filter(name__in=stale_with_unsubmitted).update(is_active=False)

        if safe_to_delete:
            logger.info(f'Deleting {len(safe_to_delete)} stale project(s) with no unsubmitted timelogs: {safe_to_delete}')
            Project.objects.filter(name__in=safe_to_delete).delete()

    User = get_user_model()
    with transaction.atomic():
        for project in projects:
            if project.name not in project_members_map:
                # Either stale (already handled above) or permission-denied — leave members intact
                continue
            data = project_members_map[project.name]
            members = data.get('members', [])
            project_lead_email = data.get('project_lead', '')
            ProjectMember.objects.filter(project=project).delete()

            lead_in_team = any(m.get('employee', '').lower() == project_lead_email for m in members)
            if project_lead_email and not lead_in_team:
                members = members + [{'employee': project_lead_email, 'role': '', 'project_lead_entry': True}]

            emails = {
                m.get('employee', '').lower()
                for m in members
                if m.get('employee')
            }
            user_map = {
                u.email.lower(): u
                for u in User.objects.filter(email__in=emails)
            }
            for email in emails:
                if email not in user_map:
                    u, _ = User.objects.get_or_create(
                        email=email,
                        defaults={'username': email}
                    )
                    user_map[email] = u

            seen = set()
            unique_members = []
            for m in members:
                email = m.get('employee', '').lower()
                if email and email not in seen:
                    seen.add(email)
                    unique_members.append(m)

            ProjectMember.objects.bulk_create([
                ProjectMember(
                    project=project,
                    user=user_map.get(m.get('employee', '').lower()),
                    role=m.get('role', ''),
                    project_lead=m.get('employee', '').lower() == project_lead_email,
                )
                for m in unique_members
            ])


FX_API_URL = 'https://api.frankfurter.dev/v1'


def get_exchange_rate(date: str, from_currency: str, to_currency: str = 'ZAR') -> float:
    """Historical FX rate for `date` (YYYY-MM-DD) from frankfurter.dev.

    Falls back to the latest available rate if `date` is missing, malformed, or in
    the future - frankfurter.dev has no rate for a date that hasn't happened yet,
    which is common for Sales Order Items with a future delivery_date milestone.
    """
    if from_currency == to_currency:
        return 1.0
    endpoint = 'latest'
    if date:
        try:
            if datetime.strptime(date, '%Y-%m-%d').date() <= datetime.now().date():
                endpoint = date
        except ValueError:
            pass
    url = f'{FX_API_URL}/{endpoint}?base={from_currency}&symbols={to_currency}'
    try:
        response = requests.get(url, timeout=ERP_TIMEOUT)
    except requests.exceptions.ConnectionError:
        raise ERPSyncError('Cannot connect to exchange rate service.')
    except requests.exceptions.Timeout:
        raise ERPSyncError('Exchange rate service request timed out.')
    if response.status_code != 200:
        raise ERPSyncError(f'Exchange rate service returned {response.status_code}.')
    rate = response.json().get('rates', {}).get(to_currency)
    if rate is None:
        raise ERPSyncError(f'No {from_currency}->{to_currency} rate available for {endpoint}.')
    return rate


def compute_sales_totals_by_project(user: get_user_model(), project_names: list) -> dict:
    """Compute net (VAT-excluded) total sales, in ZAR, from submitted Sales Orders,
    scoped to exactly the given project names.

    Links via Sales Order Item.custom_project primarily; falls back to the parent
    Sales Order.project field only for orders with no project-linked items at all.
    Project.sales_order is intentionally not used - see kartoza/timesheet-project#332.
    """
    if not project_names:
        return {}

    companies = get_erp_data(DocType.COMPANY, user=user)
    company_currency = {c['name']: c.get('default_currency') or 'ZAR' for c in companies}

    items = get_erp_data(
        DocType.SALES_ORDER_ITEM, user=user, parent=DocType.SALES_ORDER,
        filters=json.dumps([['custom_project', 'in', project_names]]),
    )
    fallback_candidates = get_erp_data(
        DocType.SALES_ORDER, user=user,
        filters=json.dumps([['docstatus', '=', 1], ['project', 'in', project_names]]),
    )

    item_parent_names = {item['parent'] for item in items}
    candidate_names = {order['name'] for order in fallback_candidates}

    orders_by_name = {}
    order_names_needed = list(item_parent_names | candidate_names)
    if order_names_needed:
        orders = get_erp_data(DocType.SALES_ORDER, user=user, filters=json.dumps([['name', 'in', order_names_needed]]))
        orders_by_name = {o['name']: o for o in orders}

    linked_order_names = set()
    if candidate_names:
        linked_items = get_erp_data(
            DocType.SALES_ORDER_ITEM, user=user, parent=DocType.SALES_ORDER,
            filters=json.dumps([['parent', 'in', list(candidate_names)], ['custom_project', 'is', 'set']]),
        )
        linked_order_names = {row['parent'] for row in linked_items}

    rate_cache = {}

    def to_zar(amount, currency, date):
        if not amount or currency == 'ZAR':
            return amount or 0
        key = (currency, date)
        if key not in rate_cache:
            rate_cache[key] = get_exchange_rate(date, currency)
        return amount * rate_cache[key]

    totals = defaultdict(float)

    for item in items:
        order = orders_by_name.get(item['parent'])
        if not order or order.get('docstatus') != 1:
            continue
        currency = company_currency.get(order.get('company'), 'ZAR')
        date = item.get('delivery_date') or order.get('delivery_date') or order.get('transaction_date')
        totals[item['custom_project']] += to_zar(item.get('base_net_amount'), currency, date)

    for order in fallback_candidates:
        if order['name'] in linked_order_names:
            continue
        date = order.get('delivery_date') or order.get('transaction_date')
        currency = company_currency.get(order.get('company'), 'ZAR')
        totals[order['project']] += to_zar(order.get('base_net_total'), currency, date)

    return dict(totals)


def pull_projects_only_from_erp(user: get_user_model(), filters: str = '') -> list:
    """Upsert projects from ERPNext into the local DB. Returns list of updated project IDs.

    Does not sync tasks or activities — call pull_tasks_from_erp / pull_activities_from_erp
    separately, or use pull_projects_from_erp to do all three at once.
    """
    projects = get_erp_data(DocType.PROJECT, user=user, filters=filters)

    if len(projects) == 0:
        raise ProjectsNotFound

    try:
        sales_totals = compute_sales_totals_by_project(user, [p['name'] for p in projects])
    except ERPSyncError:
        logger.warning('compute_sales_totals_by_project failed - leaving total_sales_amount unchanged', exc_info=True)
        sales_totals = None

    with transaction.atomic():
        updated = timezone.now()
        updated_projects = []
        for project in projects:
            project_type = project.get('project_type')
            business_unit_name = project.get('custom_business_unit', '')
            business_unit = None
            if business_unit_name:
                business_unit, _ = BusinessUnit.objects.get_or_create(name=business_unit_name)

            defaults = {
                'is_active': project.get('status', '') == 'Open',
                'updated': updated,
                'project_type': project_type.upper() if project_type else '',
                'business_unit': business_unit,
                'expected_start_date': project.get('expected_start_date') or None,
                'expected_end_date': project.get('expected_end_date') or None,
                'project_lead': _user_by_email(project.get('project_lead', '')),
                'relations_manager': _user_by_email(project.get('custom_project_relations_manager', '')),
                'customer': project.get('customer') or '',
                'repository_url': (project.get('custom_github_repo') or '').strip(),
                'rag': project.get('rag') or '',
                'expected_time': project.get('expected_time'),
                'actual_time': project.get('actual_time'),
                'progress_in_hours': project.get('progress_in_hours'),
                'percent_complete': project.get('percent_complete'),
                'estimated_costing': project.get('estimated_costing'),
                'total_costing_amount': project.get('total_costing_amount'),
                'total_billable_amount': project.get('total_billable_amount'),
                'total_billed_amount': project.get('total_billed_amount'),
                'gross_margin': project.get('gross_margin'),
                'per_gross_margin': project.get('per_gross_margin'),
            }
            if sales_totals is not None:
                defaults['total_sales_amount'] = sales_totals.get(project['name'], 0)

            _project, _ = Project.objects.update_or_create(
                name=project['name'],
                defaults=defaults,
            )
            if user:
                UserProject.objects.get_or_create(
                    user=user,
                    project=_project
                )
            updated_projects.append(_project.id)

    return updated_projects


def pull_tasks_from_erp(user: get_user_model(), updated_projects: list, filters: str = ''):
    """Upsert tasks from ERPNext for the given project IDs. Deduplicates on MultipleObjectsReturned.

    Pass filters to scope the ERP fetch (e.g. '[["project", "=", "My Project"]]').
    Without filters, all tasks are fetched and then matched against updated_projects in Python.
    """
    tasks = get_erp_data(
        DocType.TASK, preferences.TimesheetPreferences.admin_token,
        user=user, filters=filters
    )
    updated_tasks = []
    for task in tasks:
        try:
            project = Project.objects.get(name=task['project'])
        except Project.DoesNotExist:
            continue
        try:
            task_obj, _ = Task.objects.update_or_create(
                project=project,
                name=task['subject'],
                erp_id=task['name'],
                defaults={
                    'expected_time': task['expected_time'],
                    'actual_time': task['actual_time'],
                }
            )
            updated_tasks.append(task_obj.id)
        except Task.MultipleObjectsReturned:
            duplicates = Task.objects.filter(
                project=project,
                name=task['subject'],
                erp_id=task['name'],
            ).order_by('-id')
            latest = duplicates.first()
            duplicates.exclude(id=latest.id).delete()
            duplicates.update(
                expected_time=task['expected_time'],
                actual_time=task['actual_time'],
            )
            updated_tasks.append(latest.id)

    inactive_tasks = Task.objects.filter(
        project_id__in=updated_projects,
        active=True,
    ).exclude(
        id__in=updated_tasks
    ).distinct()
    count = inactive_tasks.update(active=False)
    if count:
        logger.info('Marked %d stale task(s) inactive', count)


def pull_activities_from_erp(user: get_user_model()):
    """Sync ERPNext activity types into the local Activity model."""
    activities = get_erp_data(DocType.ACTIVITY, user=user)
    for activity in activities:
        if 'name' not in activity:
            continue
        Activity.objects.get_or_create(name=activity['name'])


def pull_projects_from_erp(user: get_user_model(), filters: str = ''):
    """Full project sync: upsert projects, tasks, and activities from ERPNext."""
    updated_projects = pull_projects_only_from_erp(user, filters=filters)
    pull_tasks_from_erp(user, updated_projects)
    pull_activities_from_erp(user)


def push_timesheet_to_erp(queryset: Timelog.objects, user: get_user_model()):
    """Push local timelogs to ERPNext as Timesheet documents, grouped by project."""
    serializer = TimelogSerializerERP(
        queryset.order_by('start_time'), many=True)

    datetime_format = '%Y-%m-%d %H:%M:%S'
    timelogs = {}
    parent_ids = []

    for serializer_data in serializer.data:
        from_time = datetime.strptime(serializer_data['from_time'], datetime_format)
        to_time = datetime.strptime(serializer_data['to_time'], datetime_format)
        if from_time == to_time:
            try:
                if Timelog.objects.get(id=serializer_data.get('id')).children.count() > 0:
                    parent_ids.append(serializer_data.get('id'))
            except Timelog.DoesNotExist:
                pass
            continue
        project_name = serializer_data['project_name']
        if project_name not in timelogs:
            timelogs[project_name] = {
                'owner': serializer_data['owner_name'],
                'employee_name': serializer_data['employee_name'],
                'employee': serializer_data['employee'],
                'from_time': from_time,
                'to_time': to_time,
                'data': [serializer_data],
                'ids': [serializer_data.get('id')]
            }
        else:
            if from_time < timelogs[project_name]['from_time']:
                timelogs[project_name]['from_time'] = from_time
            if to_time > timelogs[project_name]['to_time']:
                timelogs[project_name]['to_time'] = to_time
            timelogs[serializer_data['project_name']]['data'].append(
                serializer_data
            )
            timelogs[serializer_data['project_name']]['ids'].append(
                serializer_data.get('id')
            )

    url = f'{settings.ERPNEXT_SITE_LOCATION}/api/resource/Timesheet'
    headers = get_auth_headers(user=user)
    logger.error(headers)

    submitted_timelogs = []
    for key, value in timelogs.items():
        erp_timesheet_data = {
            'employee_name': value['employee_name'],
            'employee': value['employee'],
            'title': (
                f'{value["owner"]} : '
                f'{value["from_time"].strftime("%d/%m/%y")}-'
                f'{value["to_time"].strftime("%d/%m/%y")} - {key}'
            ),
            'time_logs': value["data"]
        }
        submitted_timelogs.append(value["data"])

        logger.error(erp_timesheet_data)
        response = requests.post(
            url,
            data=json.dumps(erp_timesheet_data),
            headers=headers
        )
        if response.status_code == 200:
            logger.info('Timesheet submitted successfully')

            Timelog.objects.filter(
                id__in=value['ids']
            ).update(submitted=True)

            if parent_ids:
                Timelog.objects.filter(
                    id__in=parent_ids
                ).update(submitted=True)

        else:
            logger.error(response.text)


def get_erp_timesheet_detail(timesheet_name: str, user=None) -> dict:
    """Fetch a full Timesheet doc by name, including its time_logs child rows.

    Returns {} when the document cannot be read; a single unreadable timesheet
    should not abort the whole import.
    """
    url = (
        f'{settings.ERPNEXT_SITE_LOCATION}/api/resource/Timesheet/'
        f'{quote(timesheet_name)}?fields=["*"]'
    )
    headers = get_auth_headers(user=user)
    try:
        response = requests.get(url, headers=headers, timeout=ERP_TIMEOUT)
    except requests.exceptions.ConnectionError:
        raise ERPSyncError('Cannot connect to ERPNext.')
    except requests.exceptions.Timeout:
        raise ERPSyncError('ERPNext request timed out.')
    if response.status_code != 200:
        logger.error(
            'Failed to fetch timesheet %s: %s',
            timesheet_name, response.content
        )
        return {}
    return response.json().get('data', {})


def pull_timesheets_from_erp(
        user: get_user_model(), start_date: str, end_date: str) -> dict:
    """Import the user's submitted ERPNext timesheet entries into local Timelogs.

    Imported logs are marked as submitted, since they are already in ERPNext.
    Rows whose task or project is unknown locally are skipped and counted, and
    a row that was imported before is left untouched, so pulling the same range
    twice is a no-op.

    :return: counts of created, skipped and already present entries.
    """
    employee_id = user.profile.employee_id
    if not employee_id:
        raise ERPSyncError(
            'Your account has no ERPNext employee ID. '
            'Please sync your user data first.'
        )

    filters = json.dumps([
        ['employee', '=', employee_id],
        ['start_date', '<=', end_date],
        ['end_date', '>=', start_date],
        ['docstatus', '=', 1],
    ])
    timesheets = get_erp_data(
        DocType.TIMESHEET,
        preferences.TimesheetPreferences.admin_token,
        filters=quote(filters),
        user=user,
    )

    result = {'created': 0, 'skipped': 0, 'existing': 0}
    user_timezone = user.profile.timezone
    imported_dates = set()

    for timesheet in timesheets:
        if 'name' not in timesheet:
            continue
        detail = get_erp_timesheet_detail(timesheet['name'], user=user)
        for row in detail.get('time_logs', []):
            _import_timesheet_row(
                row, user, user_timezone, start_date, end_date,
                result, imported_dates)

    if imported_dates:
        group_imported_timelogs(user, imported_dates)

    return result


def group_imported_timelogs(user: get_user_model(), dates) -> int:
    """Join imported entries that belong together into parent/child chains.

    ERPNext stores every stretch of work as its own row, so a task worked on
    before and after a break arrives as several entries. Resuming a timelog in
    the app instead keeps one root with the rest as its children, which is what
    the dashboard renders as a single line with the combined hours.

    Entries are grouped when they share a day, project, task, activity and
    description. Activity is part of the key because editing a log copies its
    activity onto the whole chain, so grouping entries that differ by activity
    would quietly lose it.

    Chains are kept flat and never span days, matching TimesheetSerializer.
    Only imported logs are touched, so anything tracked in the app is untouched.

    :return: the number of entries that were attached to a root.
    """
    grouped = 0
    for date in dates:
        logs = Timelog.objects.filter(
            user=user,
            start_time__date=date,
        ).exclude(erp_id='').order_by('start_time')

        groups = {}
        for log in logs:
            key = (
                log.task_id, log.project_id, log.activity_id, log.description
            )
            groups.setdefault(key, []).append(log)

        for group in groups.values():
            if len(group) < 2:
                continue
            root, children = group[0], group[1:]
            if root.parent_id is not None:
                root.parent = None
                root.save(update_fields=['parent'])
            for child in children:
                if child.parent_id != root.id:
                    child.parent = root
                    child.save(update_fields=['parent'])
                    grouped += 1

    return grouped


def _import_timesheet_row(
        row: dict, user, user_timezone: str,
        start_date: str, end_date: str, result: dict, imported_dates: set) -> bool:
    """Create a single Timelog from an ERPNext time_logs row. Updates result counts."""
    erp_id = row.get('name', '')
    from_time = row.get('from_time')
    to_time = row.get('to_time')
    if not erp_id or not from_time or not to_time:
        result['skipped'] += 1
        return False

    if Timelog.objects.filter(user=user, erp_id=erp_id).exists():
        result['existing'] += 1
        return False

    try:
        start_time = convert_erp_time_to_local(
            datetime.strptime(from_time, '%Y-%m-%d %H:%M:%S.%f')
            if '.' in from_time
            else datetime.strptime(from_time, '%Y-%m-%d %H:%M:%S'),
            user_timezone
        )
        end_time = convert_erp_time_to_local(
            datetime.strptime(to_time, '%Y-%m-%d %H:%M:%S.%f')
            if '.' in to_time
            else datetime.strptime(to_time, '%Y-%m-%d %H:%M:%S'),
            user_timezone
        )
    except ValueError:
        logger.error('Unparseable time on timesheet row %s', erp_id)
        result['skipped'] += 1
        return False

    # The ERP range is inclusive of whole timesheets, which can reach past the
    # requested days, so entries outside the range are dropped here.
    if not (start_date <= start_time.strftime('%Y-%m-%d') <= end_date):
        return False

    task = Task.objects.filter(erp_id=row.get('task', '')).first()
    project = (
        task.project if task
        else Project.objects.filter(name=row.get('project', '')).first()
    )
    if not task and not project:
        result['skipped'] += 1
        return False

    Timelog.objects.create(
        user=user,
        task=task,
        project=project,
        activity=Activity.objects.filter(
            name=row.get('activity_type', '')).first(),
        description=format_erp_description(row.get('description', '')),
        start_time=start_time,
        end_time=end_time,
        timezone=user_timezone,
        submitted=True,
        erp_id=erp_id,
    )
    result['created'] += 1
    imported_dates.add(start_time.date())
    return True


def get_report_data(report_name: str, erpnext_token: str = None, filters: str = '', user=None) -> list:
    """Run a named ERPNext report and return its result rows."""
    url = (
        f'{settings.ERPNEXT_SITE_LOCATION}/api/'
        f'method/frappe.desk.query_report.run?report_name={report_name}'
    )
    if filters:
        url += '&filters=' + filters
    headers = get_auth_headers(user=user, erpnext_token=erpnext_token)
    try:
        response = requests.request(
            'GET', url, headers=headers, timeout=ERP_TIMEOUT)
    except requests.exceptions.ConnectionError:
        raise ERPSyncError('Cannot connect to ERPNext.')
    except requests.exceptions.Timeout:
        raise ERPSyncError('ERPNext request timed out.')
    if response.status_code != 200:
        logger.error(response.content)
        raise erp_http_error(response.status_code)

    response_data = response.json()
    if 'message' not in response_data:
        logger.error('Data not found')
        return []
    message = response_data['message']
    if 'result' not in message:
        logger.error('Data not found')
        return []
    return message['result']


def get_detailed_report_data(project_name: str, filters: str = '', user = None):
    """Fetch 'Timesheet Detailed Report' rows for a project."""
    if not filters:
        filters = f'{{"Project":"{project_name}"}}'
    timesheet_detail = get_report_data(
        'Timesheet%20Detailed%20Report',
        preferences.TimesheetPreferences.admin_token,
        filters,
        user)
    return timesheet_detail

def get_detailed_report_data_by_employee(employee_id: str, start_date: str, end_date: str):
    """Fetch 'Timesheet Detailed Report' rows for an employee within a date range."""
    filters = f'{{"Employee ID":"{employee_id}","start_date":"{start_date}","end_date":"{end_date}"}}'
    timesheet_detail = get_report_data(
        'Timesheet%20Detailed%20Report',
        preferences.TimesheetPreferences.admin_token,
        filters)
    return timesheet_detail

def get_sla_report_data(user=None) -> list:
    """Fetch 'SLA Report' rows (client, project, dates, sla_type, contact) from ERPNext."""
    return get_report_data(
        'SLA%20Report',
        preferences.TimesheetPreferences.admin_token,
        user=user,
    )


def pull_contracts_from_erp(user: get_user_model()) -> list:
    """Upsert Contract Tracker rows from ERPNext's 'SLA Report' into the local ContractTracker model.

    Skips rows whose project name doesn't match an already-synced local Project.
    Returns list of updated ContractTracker IDs.
    """
    rows = get_sla_report_data(user=user)
    updated_ids = []
    with transaction.atomic():
        for row in rows:
            if not isinstance(row, dict):
                continue
            project_name = row.get('project')
            if not project_name:
                continue
            project = Project.objects.filter(name=project_name).first()
            if not project:
                continue

            obj, _ = ContractTracker.objects.update_or_create(
                project=project,
                defaults={
                    'contact_email': row.get('contact_detail') or '',
                    'sla_type': row.get('sla_type') or '',
                }
            )
            updated_ids.append(obj.id)
    return updated_ids


def _resolve_issue_customer(project, raised_by: str) -> tuple:
    """Resolve (customer, is_internal) for an Issue.

    Resolution order:
    1. A SupportContactMapping override keyed on the Issue's Project name (for
       projects whose own `customer` field isn't a reliable bucket, e.g. a
       shared/internal intake project).
    2. The Project's own `customer` field, if the Project is set.
    3. A SupportContactMapping keyed on the raised-by email (exact, then domain).
    4. Unknown -> internal.
    """
    if project:
        override = SupportContactMapping.objects.filter(project_name=project.name).exclude(project_name='').first()
        if override:
            return override.customer, not bool(override.customer)

        customer = project.customer or ''
        is_internal = project.project_type == 'INTERNAL' or not customer
        return customer, is_internal

    if raised_by:
        mapping = SupportContactMapping.objects.filter(email__iexact=raised_by).first()
        if not mapping and '@' in raised_by:
            domain = raised_by.split('@')[-1]
            mapping = SupportContactMapping.objects.filter(email__iexact=f'@{domain}').first()
        if mapping:
            return mapping.customer, not bool(mapping.customer)

    return '', True


def pull_issues_from_erp(user: get_user_model(), filters: str = '') -> list:
    """Upsert Issues from ERPNext into the local Issue model.

    Resolves each issue's customer bucket via `_resolve_issue_customer` and marks
    it internal when no customer can be resolved. Returns list of updated Issue IDs.
    """
    issues = get_erp_data(
        DocType.ISSUE, preferences.TimesheetPreferences.admin_token,
        filters=filters, user=user,
    )
    updated_ids = []
    with transaction.atomic():
        for issue in issues:
            project = None
            project_name = issue.get('project')
            if project_name:
                project = Project.objects.filter(name=project_name).first()

            raised_by = issue.get('raised_by') or ''
            customer, is_internal = _resolve_issue_customer(project, raised_by)

            obj, _ = Issue.objects.update_or_create(
                erp_id=issue['name'],
                defaults={
                    'subject': issue.get('subject') or '',
                    'project': project,
                    'customer': customer,
                    'raised_by': raised_by,
                    'status': issue.get('status') or '',
                    'priority': issue.get('priority') or '',
                    'opening_date': parse_date(issue['opening_date']) if issue.get('opening_date') else None,
                    'is_internal': is_internal,
                }
            )
            updated_ids.append(obj.id)
    return updated_ids


def get_week_of_month(dt):
    """Calculate the week number within the month for a given date."""
    first_day_of_month_weekday, _ = calendar.monthrange(dt.year, dt.month)
    # Adjust start day of the week to match ISO calendar (Monday as the first day)
    adjusted_day = dt.day + first_day_of_month_weekday - 1
    return (adjusted_day // 7) + 1


def get_burndown_chart_data(project_name):
    """Return weekly hours and task totals for a burndown chart, sourced from ERPNext reports."""
    try:
        project = Project.objects.get(name=project_name)
    except Project.DoesNotExist:
        return {'error': 'Project not found'}

    aggregate_hours = Task.objects.filter(project=project).aggregate(
        total_hours=Sum('expected_time'),
        total_actual_hours=Sum('actual_time')
    )

    timesheet_detail = get_detailed_report_data(project_name)
    hours_by_week = {}

    for timesheet in timesheet_detail:
        if not isinstance(timesheet, dict):
            continue
        date_str = timesheet.get('Date')
        if not date_str:
            continue

        date_obj = datetime.strptime(date_str, '%Y-%m-%d')
        week_key = date_obj.strftime('%Y%W')  # Year and Week number
        week_of_month = get_week_of_month(date_obj)

        if week_key not in hours_by_week:
            hours_by_week[week_key] = {
                'hours': 0,
                'unbillable_hours': 0,
                'week_string': f'{calendar.month_abbr[date_obj.month]} Week {week_of_month}',
            }

        billable_hours = timesheet.get('Billable Hours', 0)
        total_hours = timesheet.get('Hours', 0)
        hours_by_week[week_key]['hours'] += total_hours
        hours_by_week[week_key]['unbillable_hours'] += (total_hours - billable_hours)

    sorted_hours = OrderedDict(sorted(hours_by_week.items()))

    return {
        'hours': sorted_hours,
        'total_hours': aggregate_hours,
        'project': project_name
    }


@retry_operation
def pull_leave_data_from_erp(user):
    """
    Retrieves leave days data from ERPNext and generates a leave schedule.
    """
    from schedule.models.schedule import Schedule
    with transaction.atomic():
        filters = []
        if user.profile.employee_id:
            filters.append(["employee", "=", user.profile.employee_id])
        else:
            filters.append(
                ["employee_name", "=", f"{user.first_name} {user.last_name}"])
        filters.append(["status", "=", "Approved"])
        leave_data = get_erp_data(
            DocType.LEAVE,
            filters=str(filters).replace('\'', '"'),
            user=user,
            **get_admin_token_kwargs()
        )
        from django.db.models import Q

        # Delete all leave first
        user_leave = Schedule.objects.filter(
            Q(activity__name__icontains='leave -') | Q(activity__name__icontains='lieu'),
            user=user
        )
        user_leave.delete()

        leave_type = {
            'Paid Annual leave': 'Leave - Paid',
            'Paid Sick Leave': 'Leave - Sick',
            'Leave in lieu of time worked': 'Time in lieu'
        }
        for leave in leave_data:
            if leave['leave_type'] in leave_type:
                activity, _ = Activity.objects.get_or_create(
                    name=leave_type[leave['leave_type']]
                )
            else:
                if 'unpaid' in leave['leave_type'].lower():
                    activity, _ = Activity.objects.get_or_create(
                        name='Leave - Unpaid'
                    )
                elif 'family' in leave['leave_type'].lower():
                    activity, _ = Activity.objects.get_or_create(
                        name='Leave - Paid Family Responsibility'
                    )
                else:
                    activity, _ = Activity.objects.get_or_create(
                        name=leave['leave_type']
                    )
            Schedule.objects.update_or_create(
                erp_id=leave['name'],
                defaults={
                    'user': user,
                    'activity': activity,
                    'start_time': leave['from_date'],
                    'end_time': leave['to_date'],
                    'notes': leave['description']
                }
            )
            leave = Schedule.objects.filter(
                start_time=leave['from_date'],
                end_time=leave['to_date'],
                user=user
            )
            if leave.count() > 1:
                leave.exclude(
                    id=leave.last().id
                ).delete()


@retry_operation
def update_schedule_countdown(user):
    with transaction.atomic():
        schedules = Schedule.objects.filter(
            user_project__user=user
        ).order_by('-start_time')
        updated_tasks = []
        for schedule in schedules:
            if not schedule.task:
                continue
            if schedule.task.id in updated_tasks:
                continue
            updated_tasks.append(
                schedule.task.id
            )
            start_time = _naive(schedule.start_time)
            end_time = _naive(schedule.end_time)
            last_update = _naive(schedule.task.last_update)

            remaining_task_days = calculate_remaining_task_days(
                schedule.task,
                start_time,
                end_time
            )
            print('updating schedule {user} : {task} - {remaining_days}'.format(
                user=user.username,
                task=schedule.task.name,
                remaining_days=remaining_task_days
            ))
            last_day_number = (
                    remaining_task_days - (schedule.end_time - schedule.start_time).days
            )
            schedule.first_day_number = remaining_task_days
            schedule.last_day_number = last_day_number
            schedule.save()

            updated = update_subsequent_schedules(
                start_time=start_time,
                task_id=schedule.task.id,
                last_day_number=last_day_number,
                excluded_schedule=schedule
            )
            if start_time < last_update:
                excluded_schedules = updated
                excluded_schedules.append(schedule.id)
                updated_previous = update_previous_schedules(
                    start_time,
                    schedule.task.id,
                    remaining_task_days,
                    excluded_schedules=excluded_schedules
                )
                updated += updated_previous
