from django.contrib import admin

from .models import Attendance, AttendanceSession, Lecture, Student


@admin.register(Lecture)
class LectureAdmin(admin.ModelAdmin):
    list_display = ("lecture_number", "name", "start_time", "end_time", "entry_start_time", "entry_end_time", "is_active")
    list_editable = ("start_time", "end_time", "entry_start_time", "entry_end_time", "is_active")


@admin.register(Student)
class StudentAdmin(admin.ModelAdmin):
    list_display = ("name", "roll_number", "branch", "semester", "email", "created_at")
    search_fields = ("name", "roll_number", "email", "branch")
    list_filter = ("branch", "semester")
    readonly_fields = ("face_encoding", "created_at")


@admin.register(AttendanceSession)
class AttendanceSessionAdmin(admin.ModelAdmin):
    list_display = ("date", "lecture", "opened_by", "finalized_at", "created_at")
    list_filter = ("lecture", "date")
    readonly_fields = ("date", "lecture", "opened_by", "finalized_at", "created_at")


@admin.register(Attendance)
class AttendanceAdmin(admin.ModelAdmin):
    list_display = ("student", "lecture", "date", "time", "exit_time", "status", "marked_manually")
    list_filter = ("date", "lecture", "status", "marked_manually")
    search_fields = ("student__name", "student__roll_number")
    readonly_fields = ("student", "session", "lecture", "date", "time", "exit_time", "last_scan_at", "entry_notified_at", "marked_manually", "status", "created_at")
