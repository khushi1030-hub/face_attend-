"""Database models for students, lectures, opened class sessions, and attendance."""
from datetime import date, datetime, time

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone


class Student(models.Model):
    name = models.CharField(max_length=120)
    roll_number = models.CharField(max_length=32)
    branch = models.CharField(max_length=80)
    semester = models.PositiveSmallIntegerField()
    email = models.EmailField(max_length=254)
    profile_image = models.ImageField(upload_to="students/%Y/%m/", blank=True)
    # JSON-encoded 128-value face vector; never expose this field to templates or APIs.
    face_encoding = models.TextField(blank=True, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["name", "roll_number"]
        constraints = [
            models.UniqueConstraint(Lower("roll_number"), name="student_roll_number_ci_uniq"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.roll_number})"


class Lecture(models.Model):
    """Configurable class lecture slot with entry time window and scheduled start/end times."""

    DEFAULT_SLOTS = (
        (1, "First Lecture", time(9, 0), time(10, 0), time(9, 0), time(9, 15)),
        (2, "Second Lecture", time(10, 15), time(11, 15), time(10, 15), time(10, 30)),
        (3, "Third Lecture", time(11, 30), time(12, 30), time(11, 30), time(11, 45)),
    )

    lecture_number = models.PositiveSmallIntegerField(unique=True)
    name = models.CharField(max_length=80)
    start_time = models.TimeField()
    end_time = models.TimeField()
    entry_start_time = models.TimeField()
    entry_end_time = models.TimeField()
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["lecture_number"]

    @classmethod
    def ensure_defaults(cls):
        """Ensure First, Second, and Third Lecture records exist and return the queryset."""
        if not cls.objects.exists():
            for num, name, start, end, entry_start, entry_end in cls.DEFAULT_SLOTS:
                cls.objects.get_or_create(
                    lecture_number=num,
                    defaults={
                        "name": name,
                        "start_time": start,
                        "end_time": end,
                        "entry_start_time": entry_start,
                        "entry_end_time": entry_end,
                    },
                )
        return cls.objects.all()

    @property
    def duration_minutes(self) -> int:
        ref = date.today()
        return max(int((datetime.combine(ref, self.end_time) - datetime.combine(ref, self.start_time)).total_seconds() // 60), 0)

    def is_within_entry_window(self, current_time: time) -> bool:
        return self.entry_start_time <= current_time <= self.entry_end_time

    def is_entry_expired(self, current_time: time) -> bool:
        return current_time > self.entry_end_time

    def is_scheduled_ended(self, current_time: time) -> bool:
        return current_time >= self.end_time

    def phase_for_now(self, target_date: date, now_local: datetime) -> str:
        """Return 'upcoming', 'entry_open', 'in_progress', or 'completed'."""
        if target_date < now_local.date():
            return "completed"
        if target_date > now_local.date():
            return "upcoming"
        now_t = now_local.time()
        if now_t >= self.end_time:
            return "completed"
        if self.entry_start_time <= now_t <= self.entry_end_time:
            return "entry_open"
        if now_t < self.entry_start_time:
            return "upcoming"
        return "in_progress"

    def __str__(self) -> str:
        return f"{self.name} ({self.start_time:%I:%M %p}–{self.end_time:%I:%M %p})"


class AttendanceSession(models.Model):
    """A lecture session explicitly opened by an admin for a date."""
    date = models.DateField(default=timezone.localdate)
    lecture = models.ForeignKey(
        Lecture,
        on_delete=models.CASCADE,
        related_name="sessions",
        null=True,
        blank=True,
    )
    opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_sessions_opened",
    )
    finalized_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-date", "lecture__lecture_number"]
        constraints = [
            models.UniqueConstraint(fields=["date", "lecture"], name="unique_session_per_date_lecture"),
        ]

    def save(self, *args, **kwargs):
        if self.lecture_id is None:
            self.lecture = Lecture.ensure_defaults().order_by("lecture_number").first()
        super().save(*args, **kwargs)

    @property
    def is_finalized(self) -> bool:
        return self.finalized_at is not None

    @property
    def is_lecture_completed(self) -> bool:
        """Automatically consider the lecture completed once its scheduled ending time is reached."""
        if self.is_finalized:
            return True
        now_local = timezone.localtime()
        if self.date < now_local.date():
            return True
        if self.date == now_local.date() and self.lecture_id:
            return now_local.time() >= self.lecture.end_time
        return False

    def __str__(self) -> str:
        lecture_label = self.lecture.name if self.lecture_id else "Session"
        return f"{lecture_label} — {self.date:%d %b %Y}"


class Attendance(models.Model):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        PRESENT = "Present", "Present"
        ABSENT = "Absent", "Absent"

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="attendance_records")
    session = models.ForeignKey(AttendanceSession, on_delete=models.CASCADE, related_name="records")
    lecture = models.ForeignKey(
        Lecture,
        on_delete=models.CASCADE,
        related_name="attendance_records",
        null=True,
        blank=True,
    )
    date = models.DateField(default=timezone.localdate)
    time = models.TimeField(null=True, blank=True)
    exit_time = models.TimeField(null=True, blank=True)
    last_scan_at = models.DateTimeField(null=True, blank=True)
    entry_notified_at = models.DateTimeField(null=True, blank=True)
    marked_manually = models.BooleanField(default=False)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ABSENT)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-date", "-last_scan_at", "-time", "student__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["student", "date", "lecture"],
                name="unique_student_attendance_per_lecture_day",
            ),
        ]
        indexes = [
            models.Index(fields=["date", "status"], name="attendance_date_status_idx"),
            models.Index(fields=["student", "date"], name="attendance_student_date_idx"),
            models.Index(fields=["lecture", "date"], name="attendance_lecture_date_idx"),
        ]

    def save(self, *args, **kwargs):
        if self.lecture_id is None and self.session_id:
            self.lecture_id = self.session.lecture_id
        super().save(*args, **kwargs)

    @property
    def duration_seconds(self) -> int | None:
        """Return total seconds spent between entry time and exit time, or None if incomplete."""
        if not self.time or not self.exit_time:
            return None
        entry_dt = datetime.combine(self.date, self.time)
        exit_dt = datetime.combine(self.date, self.exit_time)
        return max(int((exit_dt - entry_dt).total_seconds()), 0)

    @property
    def total_time_spent(self) -> str:
        """Return a human-readable duration string for completed or pending attendance."""
        seconds = self.duration_seconds
        if seconds is None:
            return "In progress" if self.status == self.Status.PENDING else "—"
        hours, remainder = divmod(seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours > 0:
            return f"{hours}h {minutes}m"
        if minutes > 0:
            return f"{minutes}m {secs}s"
        return f"{secs}s"

    def __str__(self) -> str:
        return f"{self.student.roll_number} — {self.status} — {self.date:%Y-%m-%d}"
