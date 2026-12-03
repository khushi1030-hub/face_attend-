"""Request handlers for the admin dashboard and real face-recognition workflow."""
import csv
import json
import logging
import math
import mimetypes
import uuid
from collections import defaultdict
from datetime import date, datetime

from django.contrib import messages

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm
from django.core.files.base import ContentFile
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.cache import patch_cache_control
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.utils.http import url_has_allowed_host_and_scheme

from .face_recognition_utils import (
    FaceRecognitionError,
    decode_data_url,
    find_matching_student,
    generate_face_encoding,
    recognize_face,
)
from .forms import LectureScheduleForm, StudentForm, StudentPortalLoginForm
from .models import Attendance, AttendanceSession, Lecture, Student

logger = logging.getLogger(__name__)


def private_staff_view(view):
    """Require staff access and prevent authenticated data from entering shared caches."""
    return never_cache(staff_member_required(login_url="login")(view))


@never_cache
def login_view(request):
    """Authenticate only staff accounts; student records are never self-service accounts."""
    if request.user.is_authenticated and request.user.is_staff:
        return redirect("dashboard")
    form = AuthenticationForm(request, data=request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        user = form.get_user()
        if not user.is_staff or not user.is_active:
            form.add_error(None, "This account does not have administrator access.")
        else:
            request.session.pop("student_portal_id", None)
            login(request, user)
            next_url = request.GET.get("next", "")
            if not url_has_allowed_host_and_scheme(next_url, {request.get_host()}, require_https=request.is_secure()):
                next_url = ""
            return redirect(next_url or "dashboard")
    return render(request, "login.html", {"form": form})


@private_staff_view
@require_POST
def logout_view(request):
    logout(request)
    return redirect("login")


def _today() -> date:
    return timezone.localdate()


def _resolve_active_lecture(lecture_id=None) -> Lecture:
    """Resolve the requested lecture or automatically choose the active/first lecture for the current time."""
    lectures = list(Lecture.ensure_defaults().order_by("lecture_number"))
    if lecture_id is not None and str(lecture_id).isdigit():
        for lecture in lectures:
            if lecture.pk == int(lecture_id):
                return lecture
    now_time = timezone.localtime().time()
    active_lectures = [lec for lec in lectures if lec.is_active]
    for lec in active_lectures:
        if lec.entry_start_time <= now_time <= lec.end_time:
            return lec
    for lec in active_lectures:
        if now_time < lec.entry_start_time:
            return lec
    return active_lectures[0] if active_lectures else lectures[0]


def _create_absent_rows(session: AttendanceSession) -> None:
    """Initialize every student enrolled by this session date as absent, idempotently."""
    students = Student.objects.filter(created_at__date__lte=session.date).only("id").iterator(chunk_size=500)
    pending = [
        Attendance(
            student_id=student.id,
            session=session,
            lecture=session.lecture,
            date=session.date,
            status=Attendance.Status.ABSENT,
        )
        for student in students
    ]
    if pending:
        Attendance.objects.bulk_create(pending, ignore_conflicts=True, batch_size=500)


def _open_today_session(user, lecture: Lecture | None = None) -> AttendanceSession:
    """Open one lecture session for today and create its initial absent attendance rows."""
    today = _today()
    target_lecture = lecture or _resolve_active_lecture()
    try:
        with transaction.atomic():
            session, _created = AttendanceSession.objects.get_or_create(
                date=today,
                lecture=target_lecture,
                defaults={"opened_by": user if getattr(user, "is_authenticated", False) else None},
            )
            _create_absent_rows(session)
            return session
    except IntegrityError:
        # Another request may have opened the same lecture/day between the read and insert.
        session = AttendanceSession.objects.get(date=today, lecture=target_lecture)
        _create_absent_rows(session)
        return session


def _add_student_to_open_session(student: Student) -> None:
    """A student registered after today's sessions opened still belongs in today's roll calls."""
    today = _today()
    for session in AttendanceSession.objects.filter(date=today).select_related("lecture"):
        Attendance.objects.get_or_create(
            student=student,
            date=today,
            lecture=session.lecture,
            defaults={"session": session, "status": Attendance.Status.ABSENT},
        )


def _send_entry_notification(student: Student, lecture: Lecture, record: Attendance) -> bool:
    """Send an entry confirmation email to the student's registered email address."""
    if not student.email:
        return False
    entry_label = _format_record_time(record.date, record.time)
    start_label = _format_record_time(record.date, lecture.start_time)
    end_label = _format_record_time(record.date, lecture.end_time)
    subject = f"Class Entry Notification · {lecture.name}"
    body = (
        f"Hello {student.name} ({student.roll_number}),\n\n"
        f"You have entered the class.\n\n"
        f"Lecture: {lecture.name} ({start_label} – {end_label})\n"
        f"Date: {record.date:%d %b %Y}\n"
        f"Entry Time: {entry_label}\n"
        f"Current Status: {record.status}\n\n"
        "Please scan again at the end of the lecture to record your exit time and complete attendance.\n"
    )
    try:
        sent = send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [student.email], fail_silently=False)
        if sent:
            record.entry_notified_at = timezone.now()
            record.save(update_fields=["entry_notified_at"])
        return bool(sent)
    except Exception:
        logger.exception("Failed to send entry email notification to %s", student.email)
        return False


def _store_student(form: StudentForm) -> tuple[Student | None, str | None]:
    """Validate the chosen photo with the real recognizer, then save its image and vector."""
    student = form.save(commit=False)
    webcam_data = form.cleaned_data.get("webcam_image", "")
    new_upload = bool(form.files.get("profile_image"))
    old_image_name = student.profile_image.name if student.pk and student.profile_image else ""
    image_source = None

    try:
        if webcam_data:
            image_bytes = decode_data_url(webcam_data)
            encoding = generate_face_encoding(image_bytes)
            image_source = (image_bytes, "webcam")
        elif new_upload:
            uploaded = form.cleaned_data["profile_image"]
            uploaded.seek(0)
            encoding = generate_face_encoding(uploaded)
            uploaded.seek(0)
        else:
            encoding = None

        if encoding is not None:
            existing_students = Student.objects.exclude(face_encoding="")
            if student.pk:
                existing_students = existing_students.exclude(pk=student.pk)
            matched_student, _distance = find_matching_student(
                encoding,
                existing_students.only("id", "name", "roll_number", "face_encoding"),
            )
            if matched_student is not None:
                duplicate_message = (
                    "You are already registered! Your face is already associated with an existing account "
                    f"({matched_student.name} · {matched_student.roll_number})."
                )
                target = "webcam_image" if webcam_data else "profile_image"
                form.add_error(None, duplicate_message)
                form.add_error(target, f"Matched existing student: {matched_student.name} ({matched_student.roll_number}).")
                return None, "duplicate_face"
            student.face_encoding = json.dumps([float(value) for value in encoding.tolist()])
        if webcam_data and image_source:
            image_bytes, _source = image_source
            student.profile_image.save(
                f"capture-{uuid.uuid4().hex[:12]}.jpg",
                ContentFile(image_bytes),
                save=False,
            )
        student.save()
        form.save_m2m()
        if old_image_name and student.profile_image.name != old_image_name:
            try:
                student.profile_image.storage.delete(old_image_name)
            except OSError:
                logger.warning("Could not remove superseded profile image for student id=%s", student.pk)
        _add_student_to_open_session(student)
        return student, None
    except FaceRecognitionError as error:
        target = "webcam_image" if webcam_data else "profile_image"
        form.add_error(target, error.message)
        return None, error.message
    except IntegrityError:
        form.add_error("roll_number", "A student with this roll number is already registered.")
        return None, "duplicate_roll_number"
    except Exception:
        logger.exception("Unexpected error while saving student registration")
        form.add_error(None, "We could not save this student. Check the image and details, then try again.")
        return None, "save_error"


@private_staff_view
def dashboard(request):
    today = _today()
    total_students = Student.objects.count()
    lectures = list(Lecture.ensure_defaults().order_by("lecture_number"))
    selected_lecture = _resolve_active_lecture(request.GET.get("lecture"))
    session = AttendanceSession.objects.filter(date=today, lecture=selected_lecture).select_related("lecture").first()
    if session is None:
        session = AttendanceSession.objects.filter(date=today).select_related("lecture").first()
        if session and session.lecture:
            selected_lecture = session.lecture

    present_today = pending_today = absent_today = 0
    if session:
        present_today = Attendance.objects.filter(session=session, status=Attendance.Status.PRESENT).count()
        pending_today = Attendance.objects.filter(session=session, status=Attendance.Status.PENDING).count()
        absent_today = Attendance.objects.filter(session=session, status=Attendance.Status.ABSENT).count()
    attendance_percentage = round((present_today / total_students) * 100) if total_students else 0

    recent_attendance = Attendance.objects.select_related("student", "session", "lecture").order_by(
        "-date", "-last_scan_at", "-time", "student__name"
    )[:8]
    sessions = list(
        AttendanceSession.objects.filter(date__lte=today)
        .select_related("lecture")
        .order_by("-date", "-lecture__lecture_number")[:7]
    )
    sessions.reverse()
    chart_labels = [
        f"{s.date:%d %b} (L{s.lecture.lecture_number})" if s.lecture else s.date.strftime("%d %b")
        for s in sessions
    ]
    chart_present = [
        Attendance.objects.filter(session=s, status=Attendance.Status.PRESENT).count()
        for s in sessions
    ]
    chart_absent = [
        Attendance.objects.filter(session=s, status=Attendance.Status.ABSENT).count()
        for s in sessions
    ]
    chart_total = [present + absent for present, absent in zip(chart_present, chart_absent)]
    chart_context = {
        "labels": chart_labels,
        "present": chart_present,
        "absent": chart_absent,
        "total": chart_total,
        "today_present": present_today,
        "today_pending": pending_today,
        "today_absent": absent_today,
    }
    return render(request, "dashboard.html", {
        "total_students": total_students,
        "present_today": present_today,
        "pending_today": pending_today,
        "absent_today": absent_today,
        "attendance_percentage": attendance_percentage,
        "today_session": session,
        "lectures": lectures,
        "selected_lecture": selected_lecture,
        "recent_attendance": recent_attendance,
        "chart_data": chart_context,
        "today": today,
    })


@private_staff_view
def student_list(request):
    search = request.GET.get("q", "").strip()
    queryset = Student.objects.annotate(
        total_classes=Count("attendance_records", distinct=True),
        present_classes=Count(
            "attendance_records",
            filter=Q(attendance_records__status=Attendance.Status.PRESENT),
            distinct=True,
        ),
    ).order_by("name", "roll_number")
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search) | Q(roll_number__icontains=search)
            | Q(branch__icontains=search) | Q(email__icontains=search)
        )
    page_obj = Paginator(queryset, 12).get_page(request.GET.get("page"))
    for student in page_obj.object_list:
        student.attendance_percentage = round(student.present_classes * 100 / student.total_classes) if student.total_classes else 0
    return render(request, "students.html", {"page_obj": page_obj, "search": search})


@private_staff_view
def student_create(request):
    form = StudentForm(request.POST if request.method == "POST" else None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        student, error = _store_student(form)
        if student:
            messages.success(request, f"{student.name} was registered with a verified face encoding.")
            return redirect("student-detail", pk=student.pk)
        if error not in {"duplicate_roll_number", "save_error"}:
            logger.info("Student registration was rejected by face/image validation.")
    return render(request, "student_form.html", {"form": form, "page_title": "Register student", "is_edit": False})


@private_staff_view
def student_edit(request, pk):
    student = get_object_or_404(Student, pk=pk)
    form = StudentForm(request.POST if request.method == "POST" else None, request.FILES or None, instance=student)
    if request.method == "POST" and form.is_valid():
        saved, _error = _store_student(form)
        if saved:
            messages.success(request, f"{saved.name}'s profile was updated.")
            return redirect("student-detail", pk=saved.pk)
    return render(request, "student_form.html", {
        "form": form,
        "page_title": "Edit student",
        "is_edit": True,
        "student": student,
    })


@private_staff_view
def student_delete(request, pk):
    if request.method != "POST":
        return redirect("student-detail", pk=pk)
    student = get_object_or_404(Student, pk=pk)
    name = student.name
    if student.profile_image:
        try:
            student.profile_image.delete(save=False)
        except OSError:
            logger.warning("Could not remove profile image while deleting student id=%s", student.pk)
    student.delete()
    messages.success(request, f"{name} and their attendance history were deleted.")
    return redirect("student-list")


@private_staff_view
def student_detail(request, pk):
    student = get_object_or_404(Student, pk=pk)
    enrolled_on = timezone.localtime(student.created_at).date()
    sessions_since_enrollment = AttendanceSession.objects.filter(date__gte=enrolled_on, date__lte=_today())
    total_classes = sessions_since_enrollment.count()
    enrollment_records = student.attendance_records.filter(session__in=sessions_since_enrollment)
    present = enrollment_records.filter(status=Attendance.Status.PRESENT).count()
    pending = enrollment_records.filter(status=Attendance.Status.PENDING).count()
    absent = max(total_classes - present - pending, 0)
    percentage = round(present * 100 / total_classes) if total_classes else 0
    history = enrollment_records.select_related("session").order_by("-date", "-time")
    page_obj = Paginator(history, 15).get_page(request.GET.get("page"))
    return render(request, "student_detail.html", {
        "student": student,
        "total_classes": total_classes,
        "present_count": present,
        "pending_count": pending,
        "absent_count": absent,
        "attendance_percentage": percentage,
        "page_obj": page_obj,
    })


def _serve_student_photo(student: Student) -> FileResponse:
    """Open and return a private FileResponse for a student's profile photo."""
    if not student.profile_image:
        raise Http404("Photo not found")
    try:
        student.profile_image.open("rb")
    except (FileNotFoundError, OSError):
        raise Http404("Photo not found")
    content_type = mimetypes.guess_type(student.profile_image.name)[0] or "application/octet-stream"
    response = FileResponse(student.profile_image.file, content_type=content_type)
    patch_cache_control(response, private=True, no_store=True)
    return response


@private_staff_view
def student_photo(request, pk):
    """Serve student photos only to staff; do not expose the media directory publicly."""
    return _serve_student_photo(get_object_or_404(Student, pk=pk))


@private_staff_view
def mark_attendance_page(request):
    lectures = list(Lecture.ensure_defaults().order_by("lecture_number"))
    selected_lecture = _resolve_active_lecture(request.GET.get("lecture"))
    session = _open_today_session(request.user, lecture=selected_lecture)
    now_local = timezone.localtime()
    lecture_phase = selected_lecture.phase_for_now(session.date, now_local)
    return render(request, "mark_attendance.html", {
        "today_session": session,
        "lectures": lectures,
        "selected_lecture": selected_lecture,
        "lecture_phase": lecture_phase,
        "student_count": Student.objects.count(),
        "cooldown_seconds": settings.RECOGNITION_COOLDOWN_SECONDS,
        "min_attendance_minutes": f"{settings.MIN_ATTENDANCE_MINUTES:g}",
    })


def _format_record_time(record_date: date, value) -> str:
    """Format a stored local time field consistently for JSON responses and CSV exports."""
    if not value:
        return "—"
    return timezone.localtime(timezone.make_aware(datetime.combine(record_date, value))).strftime("%I:%M %p")


def _update_record_for_scan(
    record: Attendance,
    student: Student,
    lecture: Lecture,
    mode: str,
    hold_roll: str,
    now_dt: datetime,
    now_time,
) -> tuple[bool, str, str, int]:
    """
    Apply lecture-aware entry/pending/exit state machine to a locked Attendance record.
    Returns (changed, action, message, cooldown_remaining_seconds).
    """
    cooldown_seconds = max(int(getattr(settings, "RECOGNITION_COOLDOWN_SECONDS", 15)), 0)
    min_minutes = max(float(getattr(settings, "MIN_ATTENDANCE_MINUTES", 0)), 0.0)
    min_seconds = min_minutes * 60.0

    # Permanently Present after fulfilling both entry and exit
    if record.status == Attendance.Status.PRESENT and record.time is not None and record.exit_time is not None:
        return False, "completed", f"Attendance already permanently marked Present for {lecture.name}.", 0

    # Early exit was already recorded (exited before lecture end -> status remains Pending)
    if record.time is not None and record.exit_time is not None and record.status == Attendance.Status.PENDING:
        return False, "completed_pending", f"Early exit already recorded for {lecture.name}. Status remains Pending.", 0

    # Completed earlier as Absent (e.g. duration check failed)
    if record.time is not None and record.exit_time is not None:
        return False, "completed", f"Attendance session already completed for {lecture.name}.", 0

    # Open attendance record exists (Entry recorded, Exit pending)
    if record.time is not None and record.exit_time is None:
        if mode == "entry":
            return False, "already_entered", "Entry already recorded (Pending exit).", 0
        if hold_roll and hold_roll.casefold() == student.roll_number.casefold():
            return False, "still_present", "Entry recorded (Pending). Step away and re-scan when exiting.", 0

        ref_dt = record.last_scan_at or timezone.make_aware(datetime.combine(record.date, record.time))
        elapsed = (now_dt - ref_dt).total_seconds()
        if elapsed < cooldown_seconds:
            remaining = max(int(round(cooldown_seconds - elapsed)), 1)
            return False, "cooldown", f"Entry recorded (Pending). Please wait {remaining}s before exit scan.", remaining

        # Perform EXIT
        record.exit_time = now_time
        record.last_scan_at = now_dt
        duration_secs = record.duration_seconds or 0
        if now_time < lecture.end_time:
            # Exited before scheduled lecture ending time -> remains Pending
            record.status = Attendance.Status.PENDING
            msg = (
                f"Exit recorded at {_format_record_time(record.date, now_time)} before "
                f"{lecture.name} ends ({_format_record_time(record.date, lecture.end_time)}). Status remains Pending."
            )
        else:
            entered_in_window = record.time <= lecture.entry_end_time
            if entered_in_window and duration_secs >= min_seconds:
                record.status = Attendance.Status.PRESENT
                msg = f"Exit recorded ({record.total_time_spent}). Attendance permanently marked Present for {lecture.name}."
            else:
                record.status = Attendance.Status.ABSENT
                msg = f"Exit recorded ({record.total_time_spent}). Entry/duration criteria not fulfilled; marked Absent."
        record.save(update_fields=["status", "exit_time", "last_scan_at"])
        return True, "exit", msg, 0

    # No open entry record yet
    if mode == "exit":
        return False, "no_entry", f"No open entry record found for {lecture.name}. Scan entry first.", 0

    # Enforce configured Entry Time Window
    if now_time < lecture.entry_start_time:
        return (
            False,
            "entry_not_open",
            f"Entry for {lecture.name} opens at {_format_record_time(record.date, lecture.entry_start_time)}.",
            0,
        )
    if lecture.is_entry_expired(now_time):
        return (
            False,
            "entry_closed",
            f"Entry window for {lecture.name} closed at {_format_record_time(record.date, lecture.entry_end_time)}. Only an administrator can mark late attendance manually.",
            0,
        )

    # Perform ENTRY within allowed window -> status MUST remain Pending until exit
    record.time = now_time
    record.status = Attendance.Status.PENDING
    record.last_scan_at = now_dt
    record.save(update_fields=["status", "time", "last_scan_at"])
    return True, "entry", f"Entry recorded for {lecture.name}. Attendance is Pending until exit.", 0


def _apply_attendance_scan(
    student: Student,
    session: AttendanceSession,
    today: date,
    mode: str,
    hold_roll: str = "",
) -> tuple[Attendance, bool, str, str, int]:
    """Atomically update today's lecture attendance row for an entry or exit face scan."""
    now_dt = timezone.now()
    now_time = timezone.localtime(now_dt).time().replace(microsecond=0)
    lecture = session.lecture or _resolve_active_lecture()
    try:
        with transaction.atomic():
            _create_absent_rows(session)
            record, _created = Attendance.objects.get_or_create(
                student=student,
                date=today,
                lecture=lecture,
                defaults={"session": session, "status": Attendance.Status.ABSENT},
            )
            record = Attendance.objects.select_for_update().get(pk=record.pk)
            changed, action, message, remaining = _update_record_for_scan(
                record, student, lecture, mode, hold_roll, now_dt, now_time
            )
            return record, changed, action, message, remaining
    except IntegrityError:
        # A parallel camera request may have inserted/updated the same student a moment earlier.
        with transaction.atomic():
            record = Attendance.objects.select_for_update().get(student=student, date=today, lecture=lecture)
            changed, action, message, remaining = _update_record_for_scan(
                record, student, lecture, mode, hold_roll, now_dt, now_time
            )
            return record, changed, action, message, remaining


@private_staff_view
@require_POST
def recognize_attendance(request):
    """Accept one webcam JPEG, recognize one registered face and update the active lecture session."""
    try:
        if len(request.body) > 7 * 1024 * 1024:
            return JsonResponse({"recognized": False, "attendance_marked": False, "message": "The captured frame is too large. Please try again."}, status=413)
        payload = json.loads(request.body.decode("utf-8"))
        image_data = payload.get("image", "")
        mode = str(payload.get("mode", "auto") or "auto").strip().lower()
        if mode not in {"auto", "entry", "exit"}:
            mode = "auto"
        hold_roll = str(payload.get("hold_roll", "") or "").strip()
        lecture_id = payload.get("lecture_id")
        image_bytes = decode_data_url(image_data, max_bytes=5 * 1024 * 1024)
        students = Student.objects.exclude(face_encoding="").only("id", "name", "roll_number", "email", "face_encoding")
        student, _distance = recognize_face(image_bytes, students)
        if student is None:
            return JsonResponse({
                "recognized": False,
                "attendance_marked": False,
                "message": "Student not recognized.",
            })
        today = _today()
        target_lecture = _resolve_active_lecture(lecture_id)
        session = AttendanceSession.objects.filter(date=today, lecture=target_lecture).select_related("lecture").first()
        if session is None and not lecture_id:
            session = AttendanceSession.objects.filter(date=today).select_related("lecture").first()
        if session is None:
            return JsonResponse({
                "recognized": False,
                "attendance_marked": False,
                "message": "Open today's attendance session before scanning students.",
            }, status=409)
        if session.is_finalized:
            return JsonResponse({
                "recognized": True,
                "action": "finalized",
                "attendance_marked": False,
                "student_name": student.name,
                "roll_number": student.roll_number,
                "message": f"{session.lecture.name} attendance session has been finalized.",
            }, status=409)

        lecture = session.lecture or target_lecture
        record, marked, action, message, cooldown_remaining = _apply_attendance_scan(
            student, session, today, mode, hold_roll=hold_roll
        )

        email_notified = False
        if marked and action == "entry":
            email_notified = _send_entry_notification(student, lecture, record)

        return JsonResponse({
            "recognized": True,
            "action": action,
            "attendance_marked": marked,
            "status": record.status,
            "lecture_name": lecture.name,
            "lecture_completed": lecture.is_scheduled_ended(timezone.localtime().time()),
            "email_notified": email_notified,
            "student_name": student.name,
            "roll_number": student.roll_number,
            "message": message,
            "date": today.isoformat(),
            "time": timezone.localtime().strftime("%I:%M %p"),
            "entry_time": _format_record_time(record.date, record.time) if record.time else "",
            "exit_time": _format_record_time(record.date, record.exit_time) if record.exit_time else "",
            "total_time_spent": record.total_time_spent,
            "cooldown_remaining": cooldown_remaining,
        })
    except FaceRecognitionError as error:
        code = 503 if error.code == "backend_unavailable" else 400 if error.code == "invalid_image" else 200
        message = "No face detected. Please position your face inside the detection frame." if error.code == "no_face" else error.message
        return JsonResponse({"recognized": False, "attendance_marked": False, "message": message}, status=code)
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError, TypeError):
        return JsonResponse({
            "recognized": False,
            "attendance_marked": False,
            "message": "The camera frame could not be read. Please capture another frame.",
        }, status=400)
    except DatabaseError:
        logger.exception("Database error while processing an attendance frame")
        return JsonResponse({
            "recognized": False,
            "attendance_marked": False,
            "message": "A database error occurred while recording attendance. Please try again.",
        }, status=500)
    except Exception:
        logger.exception("Unexpected error while processing an attendance frame")
        return JsonResponse({
            "recognized": False,
            "attendance_marked": False,
            "message": "Face processing is temporarily unavailable. Please try again.",
        }, status=500)


def _filtered_attendance(request):
    queryset = Attendance.objects.select_related("student", "session", "lecture").order_by(
        "-date", "-last_scan_at", "-time", "student__name"
    )
    search = request.GET.get("q", "").strip()
    date_value = request.GET.get("date", "").strip()
    student_value = request.GET.get("student", "").strip()
    lecture_value = request.GET.get("lecture", "").strip()
    if search:
        queryset = queryset.filter(Q(student__name__icontains=search) | Q(student__roll_number__icontains=search))
    if date_value:
        try:
            datetime.strptime(date_value, "%Y-%m-%d")
            queryset = queryset.filter(date=date_value)
        except ValueError:
            date_value = ""
    if student_value:
        if student_value.isdigit():
            queryset = queryset.filter(student_id=int(student_value))
        else:
            student_value = ""
    if lecture_value:
        if lecture_value.isdigit():
            queryset = queryset.filter(lecture_id=int(lecture_value))
        else:
            lecture_value = ""
    return queryset, {"q": search, "date": date_value, "student": student_value, "lecture": lecture_value}


@private_staff_view
def attendance_records(request):
    queryset, filters = _filtered_attendance(request)
    page_obj = Paginator(queryset, 15).get_page(request.GET.get("page"))
    return render(request, "attendance_records.html", {
        "page_obj": page_obj,
        "filters": filters,
        "students": Student.objects.only("id", "name", "roll_number").order_by("name"),
        "lectures": Lecture.ensure_defaults().order_by("lecture_number"),
    })


@private_staff_view
@require_POST
def attendance_toggle_status(request, pk):
    """Manually mark a student's lecture attendance Present (including late entry override) or Absent."""
    record = get_object_or_404(Attendance.objects.select_related("student", "lecture"), pk=pk)
    action = request.POST.get("action", "").strip()
    now_time = timezone.localtime().time().replace(microsecond=0)

    if action == "mark_absent" or (not action and record.status in {Attendance.Status.PRESENT, Attendance.Status.PENDING}):
        record.status = Attendance.Status.ABSENT
        record.time = None
        record.exit_time = None
        record.last_scan_at = None
        record.marked_manually = True
        record.save(update_fields=["status", "time", "exit_time", "last_scan_at", "marked_manually"])
        messages.warning(request, f"{record.student.name} marked Absent.")
    elif action == "mark_present" or (not action and record.status == Attendance.Status.ABSENT):
        record.status = Attendance.Status.PRESENT
        if record.time is None:
            record.time = record.lecture.start_time if record.lecture else now_time
        if record.exit_time is None:
            record.exit_time = record.lecture.end_time if record.lecture else now_time
        record.last_scan_at = timezone.now()
        record.marked_manually = True
        record.save(update_fields=["status", "time", "exit_time", "last_scan_at", "marked_manually"])
        messages.success(request, f"{record.student.name} manually marked Present by administrator.")

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or ""
    if not url_has_allowed_host_and_scheme(next_url, {request.get_host()}, require_https=request.is_secure()):
        next_url = "dashboard"
    return redirect(next_url)


@private_staff_view
@require_POST
def finalize_session(request):
    """Finalize a lecture session for today: any remaining Pending students without exit become Absent."""
    today = _today()
    lecture_id = request.POST.get("lecture_id")
    sessions = AttendanceSession.objects.filter(date=today)
    if lecture_id and str(lecture_id).isdigit():
        session = sessions.filter(lecture_id=int(lecture_id)).first()
    else:
        session = sessions.first()
    if session is None:
        messages.error(request, "No attendance session has been opened for today.")
        return redirect("dashboard")
    with transaction.atomic():
        pending_count = Attendance.objects.filter(session=session, status=Attendance.Status.PENDING).update(
            status=Attendance.Status.ABSENT
        )
        if not session.is_finalized:
            session.finalized_at = timezone.now()
            session.save(update_fields=["finalized_at"])
    messages.info(
        request,
        f"{session.lecture.name if session.lecture else 'Session'} finalized ({pending_count} pending record{'s' if pending_count != 1 else ''} marked Absent).",
    )
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or ""
    if not url_has_allowed_host_and_scheme(next_url, {request.get_host()}, require_https=request.is_secure()):
        next_url = "dashboard"
    return redirect(next_url)


def _safe_csv_text(value: str) -> str:
    """Neutralize spreadsheet formulas in all user-entered CSV text fields."""
    text = str(value)
    first_non_space = text.lstrip(" \t\r\n")[:1]
    if text[:1] in {"\t", "\r", "\n"} or first_non_space in {"=", "+", "-", "@"}:
        return "'" + text
    return text


def _write_attendance_csv(queryset, filename: str = "attendance_export.csv") -> HttpResponse:
    """Serialize attendance records into a spreadsheet-safe CSV download."""
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    writer = csv.writer(response)
    writer.writerow(["Student Name", "Roll Number", "Branch", "Lecture", "Date", "Entry Time", "Exit Time", "Total Time Spent", "Status"])
    for record in queryset.iterator(chunk_size=500):
        writer.writerow([
            _safe_csv_text(record.student.name),
            _safe_csv_text(record.student.roll_number),
            _safe_csv_text(record.student.branch),
            _safe_csv_text(record.lecture.name if record.lecture else "—"),
            record.date.strftime("%d-%m-%Y"),
            _format_record_time(record.date, record.time),
            _format_record_time(record.date, record.exit_time),
            record.total_time_spent,
            record.status,
        ])
    return response


@private_staff_view
def attendance_export(request):
    queryset, _filters = _filtered_attendance(request)
    return _write_attendance_csv(queryset, filename="attendance_export.csv")


@private_staff_view
def settings_view(request):
    lectures = list(Lecture.ensure_defaults().order_by("lecture_number"))
    form = PasswordChangeForm(request.user)
    lecture_forms = {}

    if request.method == "POST":
        action_type = request.POST.get("action_type", "password").strip()
        if action_type == "lecture":
            lecture_id = request.POST.get("lecture_id")
            target_lecture = get_object_or_404(Lecture, pk=lecture_id)
            l_form = LectureScheduleForm(request.POST, instance=target_lecture, prefix=f"lec-{target_lecture.pk}")
            if l_form.is_valid():
                saved = l_form.save()
                messages.success(
                    request,
                    f"{saved.name} schedule updated ({saved.start_time:%I:%M %p}–{saved.end_time:%I:%M %p}, entry {saved.entry_start_time:%I:%M %p}–{saved.entry_end_time:%I:%M %p}).",
                )
                return redirect("settings")
            lecture_forms[target_lecture.pk] = l_form
        else:
            form = PasswordChangeForm(request.user, request.POST)
            if form.is_valid():
                user = form.save()
                update_session_auth_hash(request, user)
                messages.success(request, "Your password was updated.")
                return redirect("settings")

    lecture_entries = [
        (
            lec,
            lecture_forms.get(lec.pk) or LectureScheduleForm(instance=lec, prefix=f"lec-{lec.pk}"),
        )
        for lec in lectures
    ]
    return render(request, "settings.html", {
        "form": form,
        "lecture_entries": lecture_entries,
        "timezone_name": timezone.get_current_timezone_name(),
        "recognition_tolerance": f"{settings.FACE_RECOGNITION_TOLERANCE:.2f}",
        "min_attendance_minutes": f"{settings.MIN_ATTENDANCE_MINUTES:g}",
        "cooldown_seconds": settings.RECOGNITION_COOLDOWN_SECONDS,
    })


@never_cache
def student_portal_login(request):
    """Allow registered students to sign in using their Roll Number and Email to view lecture attendance."""
    if request.session.get("student_portal_id"):
        if Student.objects.filter(pk=request.session["student_portal_id"]).exists():
            return redirect("student-portal")
        request.session.pop("student_portal_id", None)

    form = StudentPortalLoginForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        roll = form.cleaned_data["roll_number"]
        email = form.cleaned_data["email"]
        student = Student.objects.filter(roll_number__iexact=roll, email__iexact=email).first()
        if student is None:
            form.add_error(None, "No registered student matched that Roll Number and Email address.")
        else:
            # Clear any existing Django staff/admin session so a student can never inherit admin access.
            if request.user.is_authenticated:
                logout(request)
            request.session["student_portal_id"] = student.pk
            return redirect("student-portal")
    return render(request, "student_portal_login.html", {"form": form, "is_student_portal": True})


def _get_portal_student(request) -> Student | None:
    """Return the authenticated student for the Student Portal session, or None."""
    student_id = request.session.get("student_portal_id")
    if not student_id:
        return None
    student = Student.objects.filter(pk=student_id).first()
    if student is None:
        request.session.pop("student_portal_id", None)
    return student


def _format_duration_total(total_seconds: int) -> str:
    """Format cumulative classroom seconds into a readable summary string."""
    if total_seconds <= 0:
        return "0m"
    hours, rem = divmod(total_seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m"
    return f"{secs}s"


def _filtered_student_records(request, student: Student):
    """Filter a single student's attendance records by lecture, status, and date range."""
    queryset = student.attendance_records.select_related("lecture", "session").order_by("-date", "lecture__lecture_number", "-time")
    lecture_value = request.GET.get("lecture", "").strip()
    status_value = request.GET.get("status", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()

    if lecture_value and lecture_value.isdigit():
        queryset = queryset.filter(lecture_id=int(lecture_value))
    else:
        lecture_value = ""
    if status_value in {Attendance.Status.PRESENT, Attendance.Status.PENDING, Attendance.Status.ABSENT}:
        queryset = queryset.filter(status=status_value)
    else:
        status_value = ""
    if date_from:
        try:
            datetime.strptime(date_from, "%Y-%m-%d")
            queryset = queryset.filter(date__gte=date_from)
        except ValueError:
            date_from = ""
    if date_to:
        try:
            datetime.strptime(date_to, "%Y-%m-%d")
            queryset = queryset.filter(date__lte=date_to)
        except ValueError:
            date_to = ""

    return queryset, {
        "lecture": lecture_value,
        "status": status_value,
        "date_from": date_from,
        "date_to": date_to,
    }


def _attendance_goal_insight(present: int, total: int, target_pct: int = 75) -> dict:
    """Analyze whether a student meets the 75% attendance target and how many classes are needed/spare."""
    if total == 0:
        return {
            "on_track": True,
            "target": target_pct,
            "headline": "No sessions recorded yet",
            "detail": "Your attendance goal tracker activates once your first lecture session starts.",
        }
    pct = round((present * 100) / total)
    target = target_pct / 100.0
    if pct >= target_pct:
        can_skip = max(math.floor((present - target * total) / target), 0)
        detail = (
            f"You can miss up to {can_skip} upcoming lecture{'s' if can_skip != 1 else ''} and stay at or above {target_pct}%."
            if can_skip > 0
            else f"Right at the {target_pct}% threshold — attend the next lecture to keep your buffer."
        )
        return {"on_track": True, "target": target_pct, "headline": f"On track ({pct}% ≥ {target_pct}%)", "detail": detail}
    needed = max(math.ceil((target * total - present) / (1.0 - target)), 1)
    return {
        "on_track": False,
        "target": target_pct,
        "headline": f"Below {target_pct}% target ({pct}%)",
        "detail": f"Attend the next {needed} consecutive lecture{'s' if needed != 1 else ''} to reach {target_pct}%.",
    }


@never_cache
def student_portal(request):
    """Student Attendance & Analytics Dashboard showing overall insights and First/Second/Third Lecture details."""
    student = _get_portal_student(request)
    if student is None:
        return redirect("student-portal-login")

    lectures = list(Lecture.ensure_defaults().order_by("lecture_number"))
    all_records = list(
        student.attendance_records.select_related("lecture", "session").order_by("-date", "lecture__lecture_number", "-time")
    )
    filtered_qs, filters = _filtered_student_records(request, student)
    filtered_records = list(filtered_qs)

    # Overall lifetime stats for this student
    total_present = sum(1 for r in all_records if r.status == Attendance.Status.PRESENT)
    total_pending = sum(1 for r in all_records if r.status == Attendance.Status.PENDING)
    total_absent = sum(1 for r in all_records if r.status == Attendance.Status.ABSENT)
    overall_total = len(all_records)
    overall_percentage = round((total_present * 100) / overall_total) if overall_total else 0
    distinct_days = len({r.date for r in all_records})
    days_attended = len({r.date for r in all_records if r.status == Attendance.Status.PRESENT})

    completed_durations = [r.duration_seconds for r in all_records if r.duration_seconds is not None and r.status == Attendance.Status.PRESENT]
    total_seconds_spent = sum(completed_durations)
    avg_seconds_spent = round(total_seconds_spent / len(completed_durations)) if completed_durations else 0

    # Per-lecture analytics + filtered table rows
    lecture_sections = []
    chart_lecture_labels = []
    chart_lecture_present = []
    chart_lecture_pending = []
    chart_lecture_absent = []
    for lec in lectures:
        if filters["lecture"] and int(filters["lecture"]) != lec.pk:
            show_section = False
        else:
            show_section = True
        lec_all = [r for r in all_records if r.lecture_id == lec.pk]
        lec_filtered = [r for r in filtered_records if r.lecture_id == lec.pk]
        present = sum(1 for r in lec_all if r.status == Attendance.Status.PRESENT)
        pending = sum(1 for r in lec_all if r.status == Attendance.Status.PENDING)
        absent = sum(1 for r in lec_all if r.status == Attendance.Status.ABSENT)
        total = len(lec_all)
        percentage = round((present * 100) / total) if total else 0
        lec_secs = [r.duration_seconds for r in lec_all if r.duration_seconds is not None and r.status == Attendance.Status.PRESENT]
        lec_avg_time = _format_duration_total(round(sum(lec_secs) / len(lec_secs))) if lec_secs else "—"

        chart_lecture_labels.append(lec.name)
        chart_lecture_present.append(present)
        chart_lecture_pending.append(pending)
        chart_lecture_absent.append(absent)

        lecture_sections.append({
            "lecture": lec,
            "show_section": show_section,
            "records": lec_filtered,
            "present_count": present,
            "pending_count": pending,
            "absent_count": absent,
            "total_count": total,
            "percentage": percentage,
            "avg_time_spent": lec_avg_time,
        })

    # Daily attendance trend across up to 10 most recent class days
    daily_map = defaultdict(lambda: {"present": 0, "total": 0})
    for r in all_records:
        daily_map[r.date]["total"] += 1
        if r.status == Attendance.Status.PRESENT:
            daily_map[r.date]["present"] += 1
    recent_days = sorted(daily_map.keys())[-10:]
    daily_labels = [d.strftime("%d %b") for d in recent_days]
    daily_present = [daily_map[d]["present"] for d in recent_days]
    daily_total = [daily_map[d]["total"] for d in recent_days]

    chart_data = {
        "today_present": total_present,
        "today_pending": total_pending,
        "today_absent": total_absent,
        "lecture_labels": chart_lecture_labels,
        "lecture_present": chart_lecture_present,
        "lecture_pending": chart_lecture_pending,
        "lecture_absent": chart_lecture_absent,
        "daily_labels": daily_labels,
        "daily_present": daily_present,
        "daily_total": daily_total,
    }

    return render(request, "student_portal.html", {
        "is_student_portal": True,
        "student": student,
        "lectures": lectures,
        "filters": filters,
        "lecture_sections": lecture_sections,
        "filtered_count": len(filtered_records),
        "total_present": total_present,
        "total_pending": total_pending,
        "total_absent": total_absent,
        "overall_total": overall_total,
        "overall_percentage": overall_percentage,
        "distinct_days": distinct_days,
        "days_attended": days_attended,
        "total_time_spent_label": _format_duration_total(total_seconds_spent),
        "avg_time_spent_label": _format_duration_total(avg_seconds_spent) if completed_durations else "—",
        "goal_insight": _attendance_goal_insight(total_present, overall_total),
        "chart_data": chart_data,
    })


@never_cache
def student_portal_photo(request):
    """Serve the logged-in student's own profile photo inside the Student Portal."""
    student = _get_portal_student(request)
    if student is None:
        raise Http404("Unauthorized")
    return _serve_student_photo(student)


@never_cache
def student_portal_export(request):
    """Export only the logged-in student's own filtered attendance records to CSV."""
    student = _get_portal_student(request)
    if student is None:
        return redirect("student-portal-login")
    queryset, _filters = _filtered_student_records(request, student)
    safe_roll = "".join(ch for ch in student.roll_number if ch.isalnum() or ch in {"-", "_"}) or "student"
    return _write_attendance_csv(queryset, filename=f"{safe_roll}_attendance.csv")


@require_POST
def student_portal_logout(request):
    request.session.pop("student_portal_id", None)
    return redirect("student-portal-login")


def route_manifest(request):
    """Serve the complete root-level page manifest as a JSON file."""
    path = settings.BASE_DIR / "public" / "manus-routes.json"
    if not path.is_file():
        return JsonResponse({"routes": []}, status=503)
    response = JsonResponse(json.loads(path.read_text(encoding="utf-8")))
    response["Cache-Control"] = "no-cache"
    return response
