import time
from datetime import timedelta, datetime
import pytz
from bs4 import BeautifulSoup

from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, viewsets, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.views import APIView
from rest_framework.authentication import TokenAuthentication, SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from preferences import preferences
from drf_spectacular.utils import extend_schema, extend_schema_field, OpenApiParameter, OpenApiExample, OpenApiResponse
from drf_spectacular.types import OpenApiTypes

from timesheet.models import Timelog, Task, Activity, Project
from timesheet.serializers.timesheet import TimelogSerializer
from timesheet.utils.erp import (
    has_erp_credentials,
    push_timesheet_to_erp,
    pull_timesheets_from_erp,
    ERPAuthError,
    ERPPermissionError,
    ERPSyncError,
)
from timesheet.utils.sanitize import sanitize_html
from timesheet.utils.time import convert_time_to_user_timezone
from timesheet.utils.timelogs import split_timelog_by_description


def remove_empty_paragraphs(html):
    """
    Removes empty paragraphs (e.g., <p><br></p> or paragraphs that only contain whitespace)
    from the given HTML string.
    """
    soup = BeautifulSoup(html, "html.parser")
    for p in soup.find_all("p"):
        # If the paragraph contains no non-whitespace text, remove it.
        if not p.get_text(strip=True):
            p.decompose()
    return str(soup)


def clean_description(html):
    """Prepare a submitted description for storage."""
    return sanitize_html(remove_empty_paragraphs(html))


class UserSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False)


class TaskSerializer(serializers.Serializer):
    id = serializers.IntegerField()


class ActivitySerializer(serializers.Serializer):
    id = serializers.IntegerField()


class ProjectSerializer(serializers.Serializer):
    id = serializers.IntegerField()


class TimesheetSerializer(serializers.ModelSerializer):
    user = UserSerializer(required=False)
    task = TaskSerializer(required=False)
    project = ProjectSerializer(required=False)
    activity = ActivitySerializer(required=False)
    editing = serializers.SerializerMethodField()

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_editing(self, obj):
        return self.context['request'].data.get('editing', False)

    class Meta:
        model = Timelog
        fields = [
            'description',
            'start_time',
            'end_time',
            'user',
            'task',
            'project',
            'activity',
            'timezone',
            'parent',
            'editing',
            'is_paused'
        ]

    def validate_user(self, value):
        user_id = value.get('id')
        if user_id is not None and user_id != self.context['request'].user.id:
            raise PermissionDenied('You can only log time for yourself.')
        return value

    def validate_parent(self, value):
        if value and value.user_id != self.context['request'].user.id:
            raise serializers.ValidationError('Parent time log not found.')
        return value

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['description'] = sanitize_html(data['description'])
        return data

    def update(self, instance: Timelog, validated_data):
        editing = self.get_editing(instance)
        if instance.end_time and not editing:
            return instance
        start_time = validated_data.pop('start_time', None)
        parent = validated_data.pop('parent', None)
        if start_time:
            instance.start_time = start_time
        end_time = validated_data.get('end_time', None)
        task = validated_data.pop('task')
        activity = validated_data.pop('activity')
        raw_description = validated_data.pop('description', None)
        if raw_description is not None:
            instance.description = clean_description(raw_description)
        project_data = validated_data.pop('project')
        task_id = task.get('id')
        instance.project = Project.objects.get(
            id=project_data.get('id')
        )
        if task_id != '-':
            instance.task = Task.objects.get(id=task_id)
        else:
            instance.task = None
        instance.activity = Activity.objects.get(id=activity.get('id'))
        instance.end_time = end_time
        is_paused = self.context['request'].data.get('is_paused', None)
        if is_paused is not None:
            instance.is_paused = is_paused
        instance.save()

        date_changed = False
        if parent or instance.children.count() > 0:
            if parent:
                if instance.start_time.date() != parent.start_time.date():
                    date_changed = True
                    instance.parent = None
                    instance.save()
            else:
                first_child = Timelog.objects.get(id=instance.children.first().id)
                if instance.start_time.date() != first_child.start_time.date():
                    date_changed = True
                    first_child.parent = None
                    first_child.save()
                    if instance.children.count() > 0:
                        instance.children.all().exclude(
                            id=first_child.id
                        ).update(
                            parent=first_child
                        )

        if date_changed:
            return instance

        related = []
        if parent:
            root = parent.get_root_ancestor()
            related.append(root.id)
            related += [d.id for d in root.get_all_descendants()]
        elif instance.parent:
            root = instance.get_root_ancestor()
            related.append(root.id)
            related += [d.id for d in root.get_all_descendants()]
        if instance.children.count() > 0:
            related += [d.id for d in instance.get_all_descendants()]
        # Exclude self from the update set
        related = [rid for rid in set(related) if rid != instance.id]
        if len(related) > 0:
            Timelog.objects.filter(
                id__in=related
            ).update(
                description=instance.description,
                task=instance.task,
                activity=instance.activity,
                project=instance.project
            )

        return instance

    def create(self, validated_data):
        validated_data.pop('user', None)
        user = self.context['request'].user
        task = validated_data.pop('task')
        project_data = validated_data.pop('project')
        start_time = validated_data.pop('start_time')
        end_time = validated_data.get('end_time', None)
        activity = validated_data.pop('activity')
        raw_description = validated_data.pop('description', '')
        description = clean_description(raw_description)
        parent = validated_data.pop('parent', None)
        _timezone = validated_data.pop('timezone', '')

        task_id = task.get('id')
        project = Project.objects.get(
            id=project_data.get('id')
        )
        if task_id != '-':
            task = Task.objects.get(id=task_id)
        else:
            task = None
        activity = Activity.objects.get(id=activity.get('id'))

        # Set existing timesheet end_time to now
        now = convert_time_to_user_timezone(
            timezone.now(), _timezone
        ) if _timezone else timezone.now()
        Timelog.objects.filter(
            user=user,
            end_time__isnull=True
        ).update(
            end_time=now
        )

        # Check if a parent Timelog exists
        # If the start_date of the new Timelog differs from that of the parent,
        # remove the association to the parent
        if parent:
            parent_start_time = parent.start_time
            if start_time.date() != parent_start_time.date():
                parent = None

        if parent:
            root = parent.get_root_ancestor()
            root.description = description
            root.save()
            parent = root

        Timelog.objects.filter(
            user=user,
            is_paused=True
        ).update(is_paused=False)

        # Create a new timesheet
        timesheet = Timelog.objects.create(
            user=user,
            task=task,
            activity=activity,
            start_time=start_time,
            end_time=end_time,
            description=description,
            timezone=_timezone,
            parent=parent,
            project=project
        )
        return timesheet


@extend_schema(tags=['Timesheet'])
class TimesheetModelViewSet(viewsets.ModelViewSet):
    """
    API endpoint for managing timesheets.

    Provides CRUD operations for timesheet entries including creating,
    updating, and deleting time logs.
    """
    queryset = Timelog.objects.all()
    serializer_class = TimesheetSerializer
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]
    http_method_names = ['get', 'post', 'put', 'head', 'options']

    def get_queryset(self):
        return super().get_queryset().filter(user=self.request.user)

    @extend_schema(
        summary="Create a new timesheet entry",
        description="""
Creates a new timesheet entry for tracking time spent on tasks and activities.

**Important notes:**
- `end_time` is **optional**. If not provided, the timesheet will be created as a running timer.
- `user` field is optional and must be the authenticated user when provided.
- All ID fields (task, project, activity) must be integers.

**Running Timer:**
When you create a timesheet without `end_time`, it starts a running timer that can be stopped later by updating the entry with an `end_time`.

**Example - Create a completed timesheet:**
```json
{
  "description": "Fixed login bug",
  "start_time": "2025-12-30T14:00:00Z",
  "end_time": "2025-12-30T16:30:00Z",
  "task": {"id": 5},
  "project": {"id": 10},
  "activity": {"id": 1},
  "timezone": "Africa/Johannesburg",
  "parent": 0
}
```

**Example - Start a running timer:**
```json
{
  "description": "Working on new feature",
  "start_time": "2025-12-30T16:00:00Z",
  "task": {"id": 7},
  "project": {"id": 10},
  "activity": {"id": 2},
  "timezone": "Africa/Johannesburg"
}
```
        """,
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'description': {
                        'type': 'string',
                        'description': 'Description of the work done (supports HTML)'
                    },
                    'start_time': {
                        'type': 'string',
                        'format': 'date-time',
                        'description': 'Start time of the timesheet entry'
                    },
                    'end_time': {
                        'type': 'string',
                        'format': 'date-time',
                        'description': 'End time of the timesheet entry. Optional - if not provided, creates a running timer.'
                    },
                    'task': {
                        'type': 'object',
                        'properties': {
                            'id': {'type': 'integer', 'description': 'Task ID'}
                        },
                        'required': ['id']
                    },
                    'project': {
                        'type': 'object',
                        'properties': {
                            'id': {'type': 'integer', 'description': 'Project ID'}
                        },
                        'required': ['id']
                    },
                    'activity': {
                        'type': 'object',
                        'properties': {
                            'id': {'type': 'integer', 'description': 'Activity ID'}
                        },
                        'required': ['id']
                    },
                    'timezone': {
                        'type': 'string',
                        'description': 'Timezone for the timesheet entry',
                        'example': 'Africa/Johannesburg'
                    },
                    'parent': {
                        'type': 'integer',
                        'description': 'Parent timesheet ID if this is a continuation',
                        'default': 0
                    }
                },
                'required': ['description', 'start_time', 'task', 'project', 'activity', 'timezone'],
                'example': {
                    'description': 'Fixed login bug and updated tests',
                    'start_time': '2025-12-30T14:00:00Z',
                    'end_time': '2025-12-30T16:30:00Z',
                    'task': {'id': 5},
                    'project': {'id': 10},
                    'activity': {'id': 1},
                    'timezone': 'Africa/Johannesburg',
                    'parent': 0
                }
            }
        },
        responses={201: TimelogSerializer}
    )
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(
            TimelogSerializer(instance=serializer.instance, many=False).data,
            status=status.HTTP_201_CREATED,
            headers=headers)

    @extend_schema(
        summary="Update a timesheet entry",
        description="Updates an existing timesheet entry with new information.",
        responses={200: TimelogSerializer}
    )
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        if getattr(instance, '_prefetched_objects_cache', None):
            # If 'prefetch_related' has been applied to a queryset, we need to
            # forcibly invalidate the prefetch cache on the instance.
            instance._prefetched_objects_cache = {}
        return Response(
            TimelogSerializer(instance=serializer.instance, many=False).data)

    def get_serializer_context(self):
        """
        Extra context provided to the serializer class.
        """
        context = super(TimesheetModelViewSet, self).get_serializer_context()
        context.update({
            'request': self.request
        })
        return context


MAX_TIMELOGS = 100
MAX_RANGE_DAYS = 31


def parse_date_param(value, field_name):
    """
    Parses a YYYY-MM-DD query parameter, the same format the time logs are
    grouped by on the dashboard.
    """
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        raise serializers.ValidationError({
            field_name: 'Expected a date in the YYYY-MM-DD format.'
        })


@extend_schema(tags=['Timesheet'])
class TimesheetViewSet(viewsets.ViewSet):
    """
    A ViewSet for listing time logs
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="List time logs",
        description=(
            "Retrieves a list of time logs for the authenticated user. Without a "
            "date range the most recent 100 entries are returned. When `start` and "
            "`end` are given, every log started within that range is returned, plus "
            "any running or paused log so that the timer stays available while an "
            "older range is being viewed."
        ),
        parameters=[
            OpenApiParameter(
                name='start',
                type=OpenApiTypes.DATE,
                description='First day to include (YYYY-MM-DD). Must be given together with `end`.'
            ),
            OpenApiParameter(
                name='end',
                type=OpenApiTypes.DATE,
                description='Last day to include (YYYY-MM-DD). Must be given together with `start`.'
            ),
        ],
        responses={200: TimelogSerializer(many=True)}
    )
    def list(self, request):
        queryset = Timelog.objects.filter(
            user=self.request.user,
        ).order_by('-start_time')

        start = request.query_params.get('start', '')
        end = request.query_params.get('end', '')

        if not start and not end:
            queryset = queryset[:MAX_TIMELOGS]
        else:
            if not start or not end:
                raise serializers.ValidationError(
                    '`start` and `end` must be provided together.'
                )
            start_date = parse_date_param(start, 'start')
            end_date = parse_date_param(end, 'end')
            if start_date > end_date:
                raise serializers.ValidationError(
                    '`start` must not be after `end`.'
                )
            if (end_date - start_date).days > MAX_RANGE_DAYS:
                raise serializers.ValidationError(
                    f'The date range must not span more than {MAX_RANGE_DAYS} days.'
                )
            queryset = queryset.filter(
                Q(start_time__date__gte=start_date,
                  start_time__date__lte=end_date) |
                Q(end_time__isnull=True) |
                Q(is_paused=True)
            )

        serializer = TimelogSerializer(queryset, many=True)
        return Response(serializer.data)


@extend_schema(tags=['Timesheet'])
class TimeLogDeleteAPIView(APIView):
    @extend_schema(
        summary="Delete a time log",
        description="Deletes a specific time log entry. If the log has children, they are reassigned to a new parent.",
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'id': {'type': 'string', 'description': 'ID of the timelog to delete'}
                },
                'required': ['id']
            }
        },
        responses={200: None}
    )
    def post(self, request):
        timelog_id = request.data.get('id', '')
        timelog = get_object_or_404(
            Timelog, id=timelog_id, user=request.user
        )
        if timelog.children.count() > 0:
            new_parent = Timelog.objects.get(
                id=timelog.children.first().id
            )
            new_parent.parent = None
            new_parent.save()
            if timelog.children.count() > 0:
                timelog.children.all().exclude(
                    id=new_parent.id
                ).update(parent=new_parent)
        timelog.delete()
        return Response(status=200)


@extend_schema(tags=['Timesheet'])
class TimeLogDeleteAllAPIView(APIView):
    @extend_schema(
        summary="Delete multiple time logs",
        description="Deletes multiple time log entries by their IDs.",
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'ids': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': 'List of timelog IDs to delete'
                    }
                },
                'required': ['ids']
            }
        },
        responses={200: None}
    )
    def post(self, request):
        timelog_ids = request.data.get('ids', [])
        if not timelog_ids:
            return Response(
                {'error': 'No timelog IDs provided'},
                status=status.HTTP_400_BAD_REQUEST
            )
        Timelog.objects.filter(
            id__in=timelog_ids, user=request.user
        ).delete()
        return Response(status=200)


@extend_schema(tags=['Timesheet'])
class BreakTimesheet(APIView):
    """
    API endpoint for splitting a timesheet entry into multiple entries.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Break timesheet into multiple entries",
        description="Splits a single timesheet entry into multiple child entries based on bullet points in the description.",
        parameters=[
            OpenApiParameter(
                name='timelog_id',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                description='ID of the timelog to split'
            )
        ],
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'detail': {'type': 'string', 'description': 'Success message'}
                }
            },
            400: {
                'type': 'object',
                'properties': {
                    'detail': {'type': 'string', 'description': 'Error message'}
                }
            }
        }
    )
    def post(self, request, timelog_id):
        user = request.user
        timelog = get_object_or_404(Timelog, pk=timelog_id, user=user)
        created_count = split_timelog_by_description(timelog)
        if created_count == 0:
            return Response(
                {"detail": "Not enough bullet points found to split timelog."},
                status=status.HTTP_400_BAD_REQUEST
            )

        return Response(
            {
                "detail": f"Timelog split successfully. {created_count} child timelog(s) created."
            },
            status=status.HTTP_200_OK
        )


@extend_schema(tags=['Timesheet'])
class PullTimeLogsAPIView(APIView):
    """
    API endpoint for importing already submitted time logs back from ERPNext.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Pull time logs from ERP",
        description=(
            "Imports the authenticated user's submitted ERPNext timesheet "
            "entries for the given date range as local, submitted time logs. "
            "Entries that were imported before are left untouched."
        ),
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'start': {'type': 'string', 'description': 'First day to import (YYYY-MM-DD)'},
                    'end': {'type': 'string', 'description': 'Last day to import (YYYY-MM-DD)'},
                },
                'required': ['start', 'end']
            }
        },
        responses={
            200: OpenApiResponse(description='Import finished'),
            400: OpenApiResponse(description='Invalid date range'),
            401: OpenApiResponse(description='ERPNext credentials invalid or expired'),
            403: OpenApiResponse(description='No permission to read timesheets in ERPNext'),
            502: OpenApiResponse(description='ERPNext could not be reached'),
        }
    )
    def post(self, request):
        start = request.data.get('start', '')
        end = request.data.get('end', '')
        if not start or not end:
            raise serializers.ValidationError(
                '`start` and `end` must be provided together.'
            )
        start_date = parse_date_param(start, 'start')
        end_date = parse_date_param(end, 'end')
        if start_date > end_date:
            raise serializers.ValidationError('`start` must not be after `end`.')
        if (end_date - start_date).days > MAX_RANGE_DAYS:
            raise serializers.ValidationError(
                f'The date range must not span more than {MAX_RANGE_DAYS} days.'
            )

        try:
            result = pull_timesheets_from_erp(
                request.user,
                start_date.strftime('%Y-%m-%d'),
                end_date.strftime('%Y-%m-%d'),
            )
        except ERPPermissionError:
            return Response(
                {'detail': 'You do not have permission to read timesheets in ERPNext.'},
                status=403,
            )
        except ERPAuthError:
            return Response(
                {'detail': 'Your ERPNext credentials are invalid or expired. Please reconnect your account.'},
                status=401,
            )
        except ERPSyncError as e:
            return Response({'detail': str(e)}, status=502)

        messages = [f'Imported {result["created"]} time log(s) from ERPNext.']
        if result['existing']:
            messages.append(f'{result["existing"]} already imported.')
        if result['skipped']:
            messages.append(
                f'{result["skipped"]} skipped because their task is unknown here.'
            )
        return Response({**result, 'detail': ' '.join(messages)})


class SubmitTimeLogsAPIView(APIView):
    """
    API endpoint for submitting time logs to ERP system.
    """
    @extend_schema(
        tags=['Timesheet'],
        summary="Submit time logs to ERP",
        description="Submits all unsubmitted time logs for the authenticated user to the ERP system.",
        responses={
            200: OpenApiResponse(description='Submitted successfully'),
            403: OpenApiResponse(
                description='Submission unavailable',
                response={'type': 'object', 'properties': {'error': {'type': 'string'}}},
            ),
        }
    )
    def post(self, request):
        if not has_erp_credentials(request.user):
            return JsonResponse(
                {'error': 'Please connect your ERPNext account first.'},
                status=403)

        unavailable_dates = preferences.TimesheetPreferences.unavailable_dates

        if unavailable_dates:
            unavailable_dates = [_date.strip() for _date in unavailable_dates.split(',') if _date.strip()]
            today = datetime.now(pytz.timezone(preferences.TimesheetPreferences.erp_timezone)).date()

            if str(today) in unavailable_dates:
                return JsonResponse(
                    {'error': 'Timesheet submission is unavailable today.'}, status=403)

        queryset = Timelog.objects.filter(
            user=self.request.user,
            submitted=False
        )
        push_timesheet_to_erp(queryset, request.user)
        return Response(status=200)


@extend_schema(tags=['Timesheet'])
class ClearSubmittedTimesheetsAPIView(APIView):
    """
    API endpoint for clearing submitted timesheets.
    """
    @extend_schema(
        summary="Clear submitted timesheets",
        description="Deletes all submitted timesheets for the authenticated user.",
        responses={200: None}
    )
    def post(self, request):
        queryset = Timelog.objects.filter(
            user=self.request.user,
            submitted=True
        )
        queryset.delete()
        return Response(status=200)


@extend_schema(tags=['Timesheet'])
class PauseTimesheetAPIView(APIView):
    """
    API endpoint for pausing a running timesheet.
    Pausing stops the current timer and marks it as paused.
    Resuming from pause creates a new timelog as a child of the paused one.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Pause a running timesheet",
        description="""
            Pauses the currently running timesheet for the authenticated user.
            
            When paused:
            - The running timesheet's end_time is set to the current time
            - The timesheet is marked as is_paused=True
            
            **Request body:**
            ```json
            {
              "id": 123
            }
            ```
        """,
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'id': {
                        'type': 'integer',
                        'description': 'ID of the running timelog to pause'}
                },
                'required': ['id']
            }
        },
        responses={200: TimelogSerializer}
    )
    def post(self, request):
        timelog_id = request.data.get('id')
        if not timelog_id:
            return Response(
                {'error': 'Timelog ID is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            timelog = Timelog.objects.get(
                id=timelog_id,
                user=request.user,
                end_time__isnull=True
            )
        except Timelog.DoesNotExist:
            return Response(
                {'error': 'Running timelog not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        raw_description = request.data.get('description', None)
        description = None
        if raw_description is not None:
            description = clean_description(raw_description)

        now = convert_time_to_user_timezone(
            timezone.now(), timelog.timezone
        ) if timelog.timezone else timezone.now()
        timelog.end_time = now
        if description is not None:
            timelog.description = description
        timelog.save()

        Timelog.objects.filter(
            user=request.user,
            end_time__isnull=True
        ).update(end_time=now)

        Timelog.objects.filter(
            user=request.user,
            is_paused=True
        ).update(is_paused=False)

        root = timelog.get_root_ancestor()
        if description is not None:
            related_ids = [root.id] + [
                descendant.id for descendant in root.get_all_descendants()
            ]
            Timelog.objects.filter(id__in=related_ids).update(
                description=description
            )
            root.refresh_from_db()
        root.is_paused = True
        root.save()

        return Response(
            TimelogSerializer(
                instance=root, many=False
            ).data,
            status=status.HTTP_200_OK
        )
