"""Functional tests for the main Django workflows and database constraints."""
import base64
import csv
import io
import json
from datetime import date, datetime, time, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
from PIL import Image
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, transaction
from django.test import Client, TestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from .face_recognition_utils import FaceRecognitionError, compare_faces, generate_face_encoding
from .models import Attendance, AttendanceSession, Lecture, Student


def make_image_bytes(color=(245, 245, 245), image_format="JPEG"):
    output = io.BytesIO()
    Image.new("RGB", (240, 240), color=color).save(output, format=image_format)
    return output.getvalue()


def image_data_url(content=None):
    content = content if content is not None else make_image_bytes()
    return "data:image/jpeg;base64," + base64.b64encode(content).decode("ascii")


def make_uploaded_image(filename="student.jpg"):
    return SimpleUploadedFile(filename, make_image_bytes(), content_type="image/jpeg")


class StaffTestCase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="faceattend-admin",
            password="Strong-passphrase-2026!",
            is_staff=True,
            is_superuser=True,
        )
        self.client.login(username="faceattend-admin", password="Strong-passphrase-2026!")

    def make_student(self, name="Aisha Mehta", roll="23CSE101", encoding=None):
        return Student.objects.create(
            name=name,
            roll_number=roll,
            branch="Computer Science",
            semester=5,
            email=f"{roll.lower()}@college.edu",
            face_encoding=json.dumps(encoding or [0.0] * 128),
        )


class AuthenticationAndPageTests(StaffTestCase):
    def test_dashboard_requires_staff_login(self):
        self.client.logout()
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)

    def test_staff_login_and_post_logout_work(self):
        self.client.logout()
        response = self.client.post(reverse("login"), {"username": "faceattend-admin", "password": "Strong-passphrase-2026!"})
        self.assertRedirects(response, reverse("dashboard"))
        response = self.client.post(reverse("logout"))
        self.assertRedirects(response, reverse("login"))

    def test_login_form_sets_token_and_accepts_csrf_protected_post(self):
        client = Client(enforce_csrf_checks=True)
        response = client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        csrf_cookie = client.cookies.get("csrftoken")
        self.assertIsNotNone(csrf_cookie)
        response = client.post(
            reverse("login"),
            {"username": "faceattend-admin", "password": "Strong-passphrase-2026!"},
            HTTP_X_CSRFTOKEN=csrf_cookie.value,
        )
        self.assertRedirects(response, reverse("dashboard"))

    def test_logout_requires_post(self):
        response = self.client.get(reverse("logout"))
        self.assertEqual(response.status_code, 405)

    def test_all_primary_pages_render_for_staff(self):
        student = self.make_student()
        AttendanceSession.objects.create(date=timezone.localdate(), opened_by=self.user)
        urls = [
            reverse("dashboard"), reverse("student-list"), reverse("student-create"),
            reverse("mark-attendance"), reverse("attendance-records"),
            reverse("student-detail", args=[student.pk]), reverse("student-edit", args=[student.pk]),
            reverse("settings"),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_route_manifest_is_valid_json_with_page_routes(self):
        response = self.client.get(reverse("route-manifest"))
        self.assertEqual(response.status_code, 200)
        manifest = json.loads(response.content)
        self.assertEqual(set(manifest), {"routes"})
        paths = {route["path"] for route in manifest["routes"]}
        self.assertIn("/dashboard/", paths)
        self.assertIn("/students/:pk/", paths)
        self.assertNotIn("/attendance/recognize/", paths)


class StudentManagementTests(StaffTestCase):
    def setUp(self):
        super().setUp()
        self.temporary_media = TemporaryDirectory(prefix="faceattend-tests-")
        self.addCleanup(self.temporary_media.cleanup)
        self.media_settings = override_settings(MEDIA_ROOT=self.temporary_media.name)
        self.media_settings.enable()
        self.addCleanup(self.media_settings.disable)

    def test_duplicate_roll_number_is_rejected(self):
        self.make_student()
        response = self.client.post(reverse("student-create"), {
            "name": "Another Student", "roll_number": "23cse101", "branch": "CSE",
            "semester": 3, "email": "another@college.edu", "profile_image": make_uploaded_image(),
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already registered")
        self.assertEqual(Student.objects.count(), 1)

    def test_database_enforces_case_insensitive_roll_number_uniqueness(self):
        self.make_student()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Student.objects.create(
                    name="Duplicate Case",
                    roll_number="23cse101",
                    branch="Computer Science",
                    semester=5,
                    email="duplicate-case@college.edu",
                    face_encoding=json.dumps([0.0] * 128),
                )

    def test_no_face_image_is_rejected_during_registration(self):
        response = self.client.post(reverse("student-create"), {
            "name": "Blank Image", "roll_number": "23ECE201", "branch": "ECE",
            "semester": 2, "email": "blank@college.edu",
            "profile_image": SimpleUploadedFile("blank.jpg", make_image_bytes(), content_type="image/jpeg"),
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No face detected")
        self.assertFalse(Student.objects.filter(roll_number="23ECE201").exists())

    @patch("attendance.views.generate_face_encoding", return_value=np.zeros(128, dtype=np.float64))
    def test_valid_photo_registration_stores_face_encoding(self, _encoding):
        opened_session = AttendanceSession.objects.create(date=timezone.localdate(), opened_by=self.user)
        response = self.client.post(reverse("student-create"), {
            "name": "Mina Patel", "roll_number": "23CSE301", "branch": "CSE",
            "semester": 4, "email": "mina@college.edu", "profile_image": make_uploaded_image(),
        })
        student = Student.objects.get(roll_number="23CSE301")
        self.assertRedirects(response, reverse("student-detail", args=[student.pk]))
        self.assertEqual(len(json.loads(student.face_encoding)), 128)
        self.assertTrue(student.profile_image)
        self.assertEqual(Attendance.objects.get(student=student, session=opened_session).status, Attendance.Status.ABSENT)

    def test_student_can_be_edited_without_replacing_verified_face(self):
        student = self.make_student()
        response = self.client.post(reverse("student-edit", args=[student.pk]), {
            "name": "Aisha Updated", "roll_number": student.roll_number, "branch": student.branch,
            "semester": 6, "email": student.email,
        })
        student.refresh_from_db()
        self.assertRedirects(response, reverse("student-detail", args=[student.pk]))
        self.assertEqual(student.name, "Aisha Updated")
        self.assertEqual(student.semester, 6)
        self.assertEqual(len(json.loads(student.face_encoding)), 128)

    def test_student_delete_removes_student_and_attendance_history(self):
        student = self.make_student()
        session = AttendanceSession.objects.create(date=timezone.localdate(), opened_by=self.user)
        Attendance.objects.create(student=student, session=session, date=session.date)
        response = self.client.post(reverse("student-delete", args=[student.pk]))
        self.assertRedirects(response, reverse("student-list"))
        self.assertFalse(Student.objects.filter(pk=student.pk).exists())
        self.assertFalse(Attendance.objects.filter(student_id=student.pk).exists())

    def test_missing_required_fields_and_invalid_email_are_rejected(self):
        missing = self.client.post(reverse("student-create"), {})
        self.assertEqual(missing.status_code, 200)
        self.assertIn("name", missing.context["form"].errors)
        self.assertIn("profile_image", missing.context["form"].errors)
        invalid_email = self.client.post(reverse("student-create"), {
            "name": "Invalid Email", "roll_number": "23CSE402", "branch": "CSE",
            "semester": 3, "email": "not-an-email", "profile_image": make_uploaded_image(),
        })
        self.assertEqual(invalid_email.status_code, 200)
        self.assertFalse(Student.objects.filter(roll_number="23CSE402").exists())

    def test_invalid_semester_is_reported(self):
        response = self.client.post(reverse("student-create"), {
            "name": "Out of Range", "roll_number": "23CSE401", "branch": "CSE",
            "semester": 13, "email": "bad@college.edu", "profile_image": make_uploaded_image(),
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "between 1 and 12")
        self.assertFalse(Student.objects.filter(roll_number="23CSE401").exists())

    @patch("attendance.face_recognition_utils.detect_face", return_value=[(10, 100, 100, 10), (20, 180, 120, 90)])
    def test_multiple_faces_image_is_rejected_during_registration(self, _boxes):
        response = self.client.post(reverse("student-create"), {
            "name": "Group Photo", "roll_number": "23CSE403", "branch": "CSE",
            "semester": 3, "email": "group@college.edu", "profile_image": make_uploaded_image(),
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Multiple faces detected")
        self.assertFalse(Student.objects.filter(roll_number="23CSE403").exists())

    @patch("attendance.views.generate_face_encoding")
    def test_duplicate_face_same_and_different_photo_are_rejected(self, mock_encode):
        base_vector = np.zeros(128, dtype=np.float64)
        existing = self.make_student(name="Aisha Mehta", roll="23CSE101", encoding=base_vector.tolist())

        # 1. Same person, same photograph (distance = 0.0)
        mock_encode.return_value = base_vector.copy()
        same_resp = self.client.post(reverse("student-create"), {
            "name": "Aisha Clone", "roll_number": "23CSE901", "branch": "CSE",
            "semester": 5, "email": "clone1@college.edu", "profile_image": make_uploaded_image("photo_a.jpg"),
        })
        self.assertEqual(same_resp.status_code, 200)
        self.assertContains(same_resp, "You are already registered! Your face is already associated with an existing account")
        self.assertContains(same_resp, "Aisha Mehta")
        self.assertContains(same_resp, "23CSE101")
        self.assertEqual(Student.objects.count(), 1)

        # 2. Same person, different photo / lighting / angle (distance ~0.34 <= 0.48)
        lighting_shifted_vector = np.full(128, 0.03, dtype=np.float64)  # L2 norm = sqrt(128 * 0.0009) ~= 0.339
        mock_encode.return_value = lighting_shifted_vector
        diff_photo_resp = self.client.post(reverse("student-create"), {
            "name": "Aisha Second Account", "roll_number": "23CSE902", "branch": "ECE",
            "semester": 2, "email": "clone2@college.edu",
            "webcam_image": image_data_url(make_image_bytes(color=(180, 190, 200))),
        })
        self.assertEqual(diff_photo_resp.status_code, 200)
        self.assertContains(diff_photo_resp, "You are already registered! Your face is already associated with an existing account")
        self.assertContains(diff_photo_resp, "23CSE101")
        self.assertEqual(Student.objects.count(), 1)

        # Original student record remains unchanged
        existing.refresh_from_db()
        self.assertEqual(existing.name, "Aisha Mehta")
        self.assertEqual(existing.roll_number, "23CSE101")
        self.assertEqual(json.loads(existing.face_encoding), base_vector.tolist())

    @patch("attendance.views.generate_face_encoding")
    def test_different_person_registration_is_allowed(self, mock_encode):
        self.make_student(name="Aisha Mehta", roll="23CSE101", encoding=[0.0] * 128)
        mock_encode.return_value = np.ones(128, dtype=np.float64)
        response = self.client.post(reverse("student-create"), {
            "name": "Rohan Kapoor", "roll_number": "23CSE102", "branch": "CSE",
            "semester": 5, "email": "rohan@college.edu", "profile_image": make_uploaded_image("rohan.jpg"),
        })
        created = Student.objects.get(roll_number="23CSE102")
        self.assertRedirects(response, reverse("student-detail", args=[created.pk]))
        self.assertEqual(Student.objects.count(), 2)

    @patch("attendance.views.generate_face_encoding")
    def test_student_edit_allows_same_person_but_blocks_other_registered_face(self, mock_encode):
        aisha = self.make_student(name="Aisha Mehta", roll="23CSE101", encoding=[0.0] * 128)
        rohan = self.make_student(name="Rohan Kapoor", roll="23CSE102", encoding=[1.0] * 128)

        # Editing Aisha with another photo of Aisha succeeds
        mock_encode.return_value = np.full(128, 0.02, dtype=np.float64)
        ok_resp = self.client.post(reverse("student-edit", args=[aisha.pk]), {
            "name": "Aisha Mehta", "roll_number": aisha.roll_number, "branch": aisha.branch,
            "semester": 6, "email": aisha.email, "profile_image": make_uploaded_image("aisha_new.jpg"),
        })
        self.assertRedirects(ok_resp, reverse("student-detail", args=[aisha.pk]))

        # Editing Aisha with Rohan's face is blocked
        mock_encode.return_value = np.ones(128, dtype=np.float64)
        blocked_resp = self.client.post(reverse("student-edit", args=[aisha.pk]), {
            "name": "Aisha Mehta", "roll_number": aisha.roll_number, "branch": aisha.branch,
            "semester": 6, "email": aisha.email, "profile_image": make_uploaded_image("rohan.jpg"),
        })
        self.assertEqual(blocked_resp.status_code, 200)
        self.assertContains(blocked_resp, "You are already registered!")
        self.assertContains(blocked_resp, rohan.roll_number)
        aisha.refresh_from_db()
        self.assertAlmostEqual(json.loads(aisha.face_encoding)[0], 0.02)


class RecognitionUtilityTests(TestCase):
    def test_blank_image_returns_real_no_face_error(self):
        with self.assertRaises(FaceRecognitionError) as error:
            generate_face_encoding(make_image_bytes())
        self.assertEqual(error.exception.code, "no_face")
        self.assertIn("No face detected", error.exception.message)

    @patch("attendance.face_recognition_utils.detect_face", return_value=[(10, 100, 100, 10), (20, 180, 120, 90)])
    def test_multiple_face_detection_is_rejected_before_encoding(self, _boxes):
        with self.assertRaises(FaceRecognitionError) as error:
            generate_face_encoding(make_image_bytes())
        self.assertEqual(error.exception.code, "multiple_faces")

    def test_real_face_distance_comparison_is_conservative(self):
        candidate = np.zeros(128, dtype=np.float64)
        close_index, close_distance = compare_faces([[0.0] * 128], candidate)
        far_index, far_distance = compare_faces([[1.0] * 128], candidate)
        self.assertEqual(close_index, 0)
        self.assertEqual(close_distance, 0.0)
        self.assertIsNone(far_index)
        self.assertGreater(far_distance, 0.48)


class AttendanceWorkflowTests(StaffTestCase):
    def _configure_lecture(
        self,
        lecture_number=1,
        start=time(9, 0),
        end=time(10, 0),
        entry_start=time(9, 0),
        entry_end=time(9, 15),
    ):
        Lecture.ensure_defaults()
        lecture = Lecture.objects.get(lecture_number=lecture_number)
        lecture.start_time = start
        lecture.end_time = end
        lecture.entry_start_time = entry_start
        lecture.entry_end_time = entry_end
        lecture.save()
        return lecture

    def _local_dt(self, hour, minute, second=0, day_offset=0):
        target_day = timezone.localdate() + timedelta(days=day_offset)
        return timezone.make_aware(datetime.combine(target_day, time(hour, minute, second)))

    def test_opening_mark_attendance_creates_session_and_absent_rows(self):
        first = self.make_student()
        second = self.make_student(name="Mina Patel", roll="23CSE102")
        response = self.client.get(reverse("mark-attendance"))
        self.assertEqual(response.status_code, 200)
        session = AttendanceSession.objects.get(date=timezone.localdate())
        self.assertEqual(session.records.count(), 2)
        self.assertEqual(session.records.filter(status=Attendance.Status.ABSENT).count(), 2)
        self.assertSetEqual(set(session.records.values_list("student_id", flat=True)), {first.pk, second.pk})

    def test_recognized_student_is_marked_pending_sends_email_and_cooldown_blocks_duplicate(self):
        student = self.make_student()
        lecture = self._configure_lecture(1, time(9, 0), time(10, 0), time(9, 0), time(9, 15))
        self.client.get(reverse("mark-attendance") + f"?lecture={lecture.pk}")
        frame = json.dumps({"image": image_data_url(), "lecture_id": lecture.pk})
        t_entry = self._local_dt(9, 5)
        with patch("attendance.views.recognize_face", return_value=(student, 0.1)), patch(
            "django.utils.timezone.now", return_value=t_entry
        ):
            first = self.client.post(reverse("recognize-attendance"), data=frame, content_type="application/json")
            second = self.client.post(reverse("recognize-attendance"), data=frame, content_type="application/json")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["recognized"], True)
        self.assertEqual(first.json()["attendance_marked"], True)
        self.assertEqual(first.json()["action"], "entry")
        self.assertEqual(first.json()["status"], Attendance.Status.PENDING)
        self.assertEqual(first.json()["email_notified"], True)
        self.assertEqual(first.json()["student_name"], student.name)
        self.assertEqual(
            set(first.json()),
            {
                "recognized", "action", "attendance_marked", "status",
                "lecture_name", "lecture_completed", "email_notified",
                "student_name", "roll_number", "message", "date", "time",
                "entry_time", "exit_time", "total_time_spent", "cooldown_remaining",
            },
        )
        self.assertEqual(first.json()["date"], timezone.localdate().isoformat())
        self.assertTrue(first.json()["time"])
        self.assertTrue(first.json()["entry_time"])
        self.assertEqual(first.json()["exit_time"], "")

        # Entry email notification was sent to student's registered email
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [student.email])
        self.assertIn("You have entered the class.", mail.outbox[0].body)

        # Immediate repeat recognition within cooldown does not trigger exit or send duplicate email
        self.assertEqual(second.json()["attendance_marked"], False)
        self.assertEqual(second.json()["action"], "cooldown")
        self.assertEqual(second.json()["status"], Attendance.Status.PENDING)
        self.assertEqual(len(mail.outbox), 1)
        record = Attendance.objects.get(student=student, date=timezone.localdate(), lecture=lecture)
        self.assertEqual(record.status, Attendance.Status.PENDING)
        self.assertIsNone(record.exit_time)
        self.assertIsNotNone(record.entry_notified_at)
        self.assertEqual(Attendance.objects.filter(student=student, date=timezone.localdate(), lecture=lecture).count(), 1)

    def test_unknown_face_creates_no_attendance(self):
        self.make_student()
        self.client.get(reverse("mark-attendance"))
        with patch("attendance.views.recognize_face", return_value=(None, 0.8)):
            response = self.client.post(
                reverse("recognize-attendance"),
                data=json.dumps({"image": image_data_url()}),
                content_type="application/json",
            )
        self.assertEqual(response.json()["message"], "Student not recognized.")
        self.assertEqual(Attendance.objects.filter(status=Attendance.Status.PRESENT).count(), 0)

    def test_no_face_frame_does_not_mark_attendance(self):
        self.make_student()
        self.client.get(reverse("mark-attendance"))
        response = self.client.post(
            reverse("recognize-attendance"),
            data=json.dumps({"image": image_data_url()}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("No face detected", response.json()["message"])
        self.assertEqual(Attendance.objects.filter(status=Attendance.Status.PRESENT).count(), 0)

    @patch("attendance.face_recognition_utils.detect_face", return_value=[(10, 100, 100, 10), (20, 180, 120, 90)])
    def test_multiple_face_frame_does_not_mark_attendance(self, _boxes):
        self.make_student()
        self.client.get(reverse("mark-attendance"))
        response = self.client.post(
            reverse("recognize-attendance"),
            data=json.dumps({"image": image_data_url()}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Multiple faces detected", response.json()["message"])
        self.assertEqual(Attendance.objects.filter(status=Attendance.Status.PRESENT).count(), 0)

    def test_invalid_frame_returns_structured_error(self):
        response = self.client.post(
            reverse("recognize-attendance"),
            data=json.dumps({"image": "bad-data"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("message", response.json())
        self.assertNotIn("face_encoding", response.json())

    def test_database_prevents_duplicate_student_date(self):
        student = self.make_student()
        session = AttendanceSession.objects.create(date=timezone.localdate(), opened_by=self.user)
        Attendance.objects.create(student=student, session=session, date=session.date)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Attendance.objects.create(student=student, session=session, date=session.date)

    def test_student_detail_uses_session_days_on_or_after_enrollment(self):
        student = self.make_student()
        today = timezone.localdate()
        earlier = today - timedelta(days=1)
        earlier_session = AttendanceSession.objects.create(date=earlier, opened_by=self.user)
        current_session = AttendanceSession.objects.create(date=today, opened_by=self.user)
        Attendance.objects.create(student=student, session=earlier_session, date=earlier, status=Attendance.Status.PRESENT)
        Attendance.objects.create(student=student, session=current_session, date=today, status=Attendance.Status.ABSENT)
        response = self.client.get(reverse("student-detail", args=[student.pk]))
        self.assertEqual(response.context["total_classes"], 1)
        self.assertEqual(response.context["present_count"], 0)
        self.assertEqual(response.context["absent_count"], 1)
        self.assertEqual(response.context["attendance_percentage"], 0)

    def test_csv_escapes_formula_inputs_in_every_user_text_column(self):
        student = self.make_student(name="=HYPERLINK(\"x\")", roll="+12345")
        student.branch = "@SUM(A1:A2)"
        student.save(update_fields=["branch"])
        session = AttendanceSession.objects.create(date=timezone.localdate(), opened_by=self.user)
        Attendance.objects.create(student=student, session=session, date=session.date)
        response = self.client.get(reverse("attendance-export"))
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(rows[1][0], "'=HYPERLINK(\"x\")")
        self.assertEqual(rows[1][1], "'+12345")
        self.assertEqual(rows[1][2], "'@SUM(A1:A2)")

    def test_dashboard_statistics_come_from_database_rows(self):
        student = self.make_student()
        self.client.get(reverse("mark-attendance"))
        record = Attendance.objects.get(student=student, date=timezone.localdate())
        record.status = Attendance.Status.PRESENT
        record.time = timezone.localtime().time().replace(microsecond=0)
        record.save(update_fields=["status", "time"])
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.context["total_students"], 1)
        self.assertEqual(response.context["present_today"], 1)
        self.assertEqual(response.context["absent_today"], 0)
        self.assertEqual(response.context["attendance_percentage"], 100)
        self.assertContains(response, "Attendance trend")

    def test_search_date_student_filters_pagination_and_csv_use_database(self):
        one = self.make_student(name="Aisha Mehta", roll="23CSE101")
        two = self.make_student(name="Mina Patel", roll="23ECE201")
        day = timezone.localdate()
        session = AttendanceSession.objects.create(date=day, opened_by=self.user)
        Attendance.objects.create(student=one, session=session, date=day, status=Attendance.Status.PRESENT, time=timezone.localtime().time())
        Attendance.objects.create(student=two, session=session, date=day, status=Attendance.Status.ABSENT)
        filtered = self.client.get(reverse("attendance-records"), {"q": "Aisha", "date": day.isoformat(), "student": one.pk})
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.context["page_obj"].paginator.count, 1)
        self.assertContains(filtered, one.roll_number)
        exported = self.client.get(reverse("attendance-export"), {"student": one.pk})
        rows = list(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["Student Name", "Roll Number", "Branch", "Lecture", "Date", "Entry Time", "Exit Time", "Total Time Spent", "Status"])
        self.assertEqual(rows[1][0], one.name)
        self.assertEqual(rows[1][1], one.roll_number)
        self.assertEqual(rows[1][-1], Attendance.Status.PRESENT)

        for offset in range(1, 17):
            old_day = day - timedelta(days=offset)
            old_session = AttendanceSession.objects.create(date=old_day, opened_by=self.user)
            Attendance.objects.create(student=one, session=old_session, date=old_day, status=Attendance.Status.ABSENT)
        page_two = self.client.get(reverse("attendance-records"), {"student": one.pk, "page": 2})
        self.assertEqual(page_two.status_code, 200)
        self.assertEqual(page_two.context["page_obj"].number, 2)

    def test_attendance_toggle_status_mark_absent_and_present(self):
        student = self.make_student(name="Rahul Sharma", roll="23CSE105")
        day = timezone.localdate()
        session = AttendanceSession.objects.create(date=day, opened_by=self.user)
        record = Attendance.objects.create(
            student=student,
            session=session,
            date=day,
            status=Attendance.Status.PRESENT,
            time=timezone.localtime().time(),
        )

        # Mark Absent (e.g. left early)
        response = self.client.post(
            reverse("attendance-toggle", args=[record.pk]),
            {"action": "mark_absent", "next": reverse("dashboard")},
        )
        self.assertRedirects(response, reverse("dashboard"))
        record.refresh_from_db()
        self.assertEqual(record.status, Attendance.Status.ABSENT)
        self.assertIsNone(record.time)

        # Mark Present
        response = self.client.post(
            reverse("attendance-toggle", args=[record.pk]),
            {"action": "mark_present", "next": reverse("dashboard")},
        )
        self.assertRedirects(response, reverse("dashboard"))
        record.refresh_from_db()
        self.assertEqual(record.status, Attendance.Status.PRESENT)
        self.assertIsNotNone(record.time)

    def test_auto_entry_pending_then_exit_at_scheduled_end_marks_present_and_reentry_policy(self):
        student = self.make_student(name="Samir Khan", roll="23CSE109")
        lecture = self._configure_lecture(1, time(9, 0), time(10, 0), time(9, 0), time(9, 15))
        self.client.get(reverse("mark-attendance") + f"?lecture={lecture.pk}")
        frame_auto = json.dumps({"image": image_data_url(), "lecture_id": lecture.pk})

        t_entry = self._local_dt(9, 5)
        t_exit = self._local_dt(10, 2)

        with patch("attendance.views.recognize_face", return_value=(student, 0.1)):
            # 1. Student enters within entry window -> Entry Time saved -> Pending
            with patch("django.utils.timezone.now", return_value=t_entry):
                entry_resp = self.client.post(reverse("recognize-attendance"), data=frame_auto, content_type="application/json")
            self.assertEqual(entry_resp.json()["attendance_marked"], True)
            self.assertEqual(entry_resp.json()["action"], "entry")
            self.assertEqual(entry_resp.json()["status"], Attendance.Status.PENDING)
            record = Attendance.objects.get(student=student, date=timezone.localdate(), lecture=lecture)
            self.assertEqual(record.status, Attendance.Status.PENDING)
            self.assertIsNotNone(record.time)
            self.assertIsNone(record.exit_time)

            # 2. Student remains inside -> dashboard shows Pending (not Absent)
            dash = self.client.get(reverse("dashboard") + f"?lecture={lecture.pk}")
            self.assertEqual(dash.context["pending_today"], 1)
            self.assertEqual(dash.context["present_today"], 0)
            self.assertEqual(dash.context["absent_today"], 0)
            self.assertContains(dash, "In progress")

            # Continuous camera presence with hold_roll does not trigger premature exit even after lecture ends
            with patch("django.utils.timezone.now", return_value=t_exit):
                held_resp = self.client.post(
                    reverse("recognize-attendance"),
                    data=json.dumps({"image": image_data_url(), "lecture_id": lecture.pk, "hold_roll": student.roll_number}),
                    content_type="application/json",
                )
            self.assertEqual(held_resp.json()["attendance_marked"], False)
            self.assertEqual(held_resp.json()["action"], "still_present")
            record.refresh_from_db()
            self.assertEqual(record.status, Attendance.Status.PENDING)

            # 3. Student re-detected at/after scheduled ending time -> Exit Time saved -> Permanently Present
            with patch("django.utils.timezone.now", return_value=t_exit):
                exit_resp = self.client.post(reverse("recognize-attendance"), data=frame_auto, content_type="application/json")
            self.assertEqual(exit_resp.json()["attendance_marked"], True)
            self.assertEqual(exit_resp.json()["action"], "exit")
            self.assertEqual(exit_resp.json()["status"], Attendance.Status.PRESENT)
            self.assertEqual(exit_resp.json()["lecture_completed"], True)
            self.assertTrue(exit_resp.json()["entry_time"])
            self.assertTrue(exit_resp.json()["exit_time"])
            self.assertIn("57m", exit_resp.json()["total_time_spent"])
            record.refresh_from_db()
            self.assertEqual(record.status, Attendance.Status.PRESENT)
            self.assertIsNotNone(record.time)
            self.assertIsNotNone(record.exit_time)

            # 4. Student scans again after completing lecture -> remains permanently Present, single row preserved
            with patch("django.utils.timezone.now", return_value=self._local_dt(10, 5)):
                again_resp = self.client.post(reverse("recognize-attendance"), data=frame_auto, content_type="application/json")
            self.assertEqual(again_resp.json()["attendance_marked"], False)
            self.assertEqual(again_resp.json()["action"], "completed")
            self.assertEqual(Attendance.objects.filter(student=student, date=timezone.localdate(), lecture=lecture).count(), 1)

    def test_early_exit_before_lecture_end_stays_pending(self):
        student = self.make_student(name="Neha Verma", roll="23CSE112")
        lecture = self._configure_lecture(1, time(9, 0), time(10, 0), time(9, 0), time(9, 15))
        self.client.get(reverse("mark-attendance") + f"?lecture={lecture.pk}")
        frame_auto = json.dumps({"image": image_data_url(), "lecture_id": lecture.pk})

        with patch("attendance.views.recognize_face", return_value=(student, 0.1)):
            with patch("django.utils.timezone.now", return_value=self._local_dt(9, 5)):
                self.client.post(reverse("recognize-attendance"), data=frame_auto, content_type="application/json")
            # Exits at 09:40 (before scheduled 10:00 end time)
            with patch("django.utils.timezone.now", return_value=self._local_dt(9, 40)):
                exit_resp = self.client.post(reverse("recognize-attendance"), data=frame_auto, content_type="application/json")

        self.assertEqual(exit_resp.json()["attendance_marked"], True)
        self.assertEqual(exit_resp.json()["action"], "exit")
        self.assertEqual(exit_resp.json()["status"], Attendance.Status.PENDING)
        record = Attendance.objects.get(student=student, date=timezone.localdate(), lecture=lecture)
        self.assertEqual(record.status, Attendance.Status.PENDING)
        self.assertIsNotNone(record.time)
        self.assertIsNotNone(record.exit_time)

    def test_entry_window_closes_automatically_and_admin_can_mark_late_student(self):
        student = self.make_student(name="Late Student", roll="23CSE113")
        lecture = self._configure_lecture(1, time(9, 0), time(10, 0), time(9, 0), time(9, 15))
        self.client.get(reverse("mark-attendance") + f"?lecture={lecture.pk}")
        frame_auto = json.dumps({"image": image_data_url(), "lecture_id": lecture.pk})

        with patch("attendance.views.recognize_face", return_value=(student, 0.1)):
            # Before entry window
            with patch("django.utils.timezone.now", return_value=self._local_dt(8, 50)):
                early_resp = self.client.post(reverse("recognize-attendance"), data=frame_auto, content_type="application/json")
            self.assertEqual(early_resp.json()["action"], "entry_not_open")
            self.assertEqual(early_resp.json()["attendance_marked"], False)

            # After entry window closed (09:20 > 09:15)
            with patch("django.utils.timezone.now", return_value=self._local_dt(9, 20)):
                late_resp = self.client.post(reverse("recognize-attendance"), data=frame_auto, content_type="application/json")
            self.assertEqual(late_resp.json()["action"], "entry_closed")
            self.assertEqual(late_resp.json()["attendance_marked"], False)
            self.assertEqual(len(mail.outbox), 0)

        record = Attendance.objects.get(student=student, date=timezone.localdate(), lecture=lecture)
        self.assertEqual(record.status, Attendance.Status.ABSENT)
        self.assertIsNone(record.time)

        # Only admin can manually mark late student Present
        manual = self.client.post(
            reverse("attendance-toggle", args=[record.pk]),
            {"action": "mark_present", "next": reverse("dashboard")},
        )
        self.assertRedirects(manual, reverse("dashboard"))
        record.refresh_from_db()
        self.assertEqual(record.status, Attendance.Status.PRESENT)
        self.assertTrue(record.marked_manually)

    def test_admin_can_configure_lecture_schedule_and_student_portal_displays_three_lectures(self):
        lecture1 = self._configure_lecture(1, time(9, 0), time(10, 0), time(9, 0), time(9, 15))
        # Admin updates First Lecture timings via Settings
        resp = self.client.post(reverse("settings"), {
            "action_type": "lecture",
            "lecture_id": lecture1.pk,
            f"lec-{lecture1.pk}-name": "First Lecture",
            f"lec-{lecture1.pk}-start_time": "08:30",
            f"lec-{lecture1.pk}-end_time": "09:30",
            f"lec-{lecture1.pk}-entry_start_time": "08:30",
            f"lec-{lecture1.pk}-entry_end_time": "08:45",
            f"lec-{lecture1.pk}-is_active": "on",
        })
        self.assertRedirects(resp, reverse("settings"))
        lecture1.refresh_from_db()
        self.assertEqual(lecture1.start_time, time(8, 30))
        self.assertEqual(lecture1.end_time, time(9, 30))
        self.assertEqual(lecture1.entry_end_time, time(8, 45))
        self.assertEqual(lecture1.duration_minutes, 60)

        # Create attendance records across Lectures 1, 2, and 3 for a student
        student = self.make_student(name="Ananya Roy", roll="23CSE120")
        today = timezone.localdate()
        l2 = Lecture.objects.get(lecture_number=2)
        l3 = Lecture.objects.get(lecture_number=3)
        s1 = AttendanceSession.objects.create(date=today, lecture=lecture1, opened_by=self.user)
        s2 = AttendanceSession.objects.create(date=today, lecture=l2, opened_by=self.user)
        s3 = AttendanceSession.objects.create(date=today, lecture=l3, opened_by=self.user)
        Attendance.objects.create(student=student, session=s1, lecture=lecture1, date=today, time=time(8, 32), exit_time=time(9, 31), status=Attendance.Status.PRESENT)
        Attendance.objects.create(student=student, session=s2, lecture=l2, date=today, time=time(10, 18), status=Attendance.Status.PENDING)
        Attendance.objects.create(student=student, session=s3, lecture=l3, date=today, status=Attendance.Status.ABSENT)

        # Student signs in to Student Attendance Portal
        student_client = Client()
        login_resp = student_client.post(reverse("student-portal-login"), {
            "roll_number": "23cse120",
            "email": student.email,
        })
        self.assertRedirects(login_resp, reverse("student-portal"))
        portal = student_client.get(reverse("student-portal"))
        self.assertEqual(portal.status_code, 200)
        self.assertContains(portal, "First Lecture Attendance")
        self.assertContains(portal, "Second Lecture Attendance")
        self.assertContains(portal, "Third Lecture Attendance")
        self.assertEqual(len(portal.context["lecture_sections"]), 3)
        self.assertEqual(portal.context["total_present"], 1)
        self.assertEqual(portal.context["total_pending"], 1)
        self.assertEqual(portal.context["total_absent"], 1)

    def test_student_portal_analytics_filtering_goal_insight_and_csv_isolation(self):
        ananya = self.make_student(name="Ananya Roy", roll="23CSE120")
        other = self.make_student(name="Vikram Sen", roll="23CSE121")
        l1 = self._configure_lecture(1, time(9, 0), time(10, 0), time(9, 0), time(9, 15))
        l2 = Lecture.objects.get(lecture_number=2)
        l3 = Lecture.objects.get(lecture_number=3)
        today = timezone.localdate()
        s1 = AttendanceSession.objects.create(date=today, lecture=l1, opened_by=self.user)
        s2 = AttendanceSession.objects.create(date=today, lecture=l2, opened_by=self.user)
        s3 = AttendanceSession.objects.create(date=today, lecture=l3, opened_by=self.user)

        Attendance.objects.create(student=ananya, session=s1, lecture=l1, date=today, time=time(9, 1), exit_time=time(10, 0), status=Attendance.Status.PRESENT)
        Attendance.objects.create(student=ananya, session=s2, lecture=l2, date=today, time=time(10, 16), status=Attendance.Status.PENDING)
        Attendance.objects.create(student=ananya, session=s3, lecture=l3, date=today, status=Attendance.Status.ABSENT)
        Attendance.objects.create(student=other, session=s1, lecture=l1, date=today, time=time(9, 0), exit_time=time(10, 0), status=Attendance.Status.PRESENT)

        anon_client = Client()
        self.assertRedirects(anon_client.get(reverse("student-portal")), reverse("student-portal-login"))
        self.assertRedirects(anon_client.get(reverse("student-portal-export")), reverse("student-portal-login"))
        self.assertEqual(anon_client.get(reverse("student-portal-photo")).status_code, 404)

        anon_client.post(reverse("student-portal-login"), {"roll_number": "23CSE120", "email": ananya.email})
        portal = anon_client.get(reverse("student-portal"))
        self.assertEqual(portal.status_code, 200)
        self.assertEqual(portal.context["total_time_spent_label"], "59m")
        self.assertEqual(portal.context["goal_insight"]["on_track"], False)
        self.assertIn("Below 75% target", portal.context["goal_insight"]["headline"])
        self.assertEqual(portal.context["chart_data"]["lecture_present"], [1, 0, 0])

        # Filter by status=Present
        filtered = anon_client.get(reverse("student-portal"), {"status": "Present"})
        self.assertEqual(filtered.context["filtered_count"], 1)

        # CSV export contains only Ananya's rows, never Vikram's
        csv_resp = anon_client.get(reverse("student-portal-export"))
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 4)  # header + 3 lectures
        self.assertTrue(all(r[1] == "23CSE120" for r in rows[1:]))

        # Logout clears portal session
        logout_resp = anon_client.post(reverse("student-portal-logout"))
        self.assertRedirects(logout_resp, reverse("student-portal-login"))
        self.assertRedirects(anon_client.get(reverse("student-portal")), reverse("student-portal-login"))

    def test_student_cannot_access_admin_portal_or_inherit_staff_session(self):
        student = self.make_student(name="Ananya Roy", roll="23CSE120")

        # Even if an admin was previously logged into this same browser session, logging in as a student
        # clears the admin session and blocks all admin routes.
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)
        login_resp = self.client.post(reverse("student-portal-login"), {
            "roll_number": student.roll_number,
            "email": student.email,
        })
        self.assertRedirects(login_resp, reverse("student-portal"))

        portal_page = self.client.get(reverse("student-portal"))
        self.assertNotContains(portal_page, "Admin Portal")

        blocked_get_urls = [
            reverse("dashboard"),
            reverse("student-list"),
            reverse("student-create"),
            reverse("mark-attendance"),
            reverse("attendance-records"),
            reverse("attendance-export"),
            reverse("settings"),
            reverse("login"),
            "/admin/",
        ]
        for url in blocked_get_urls:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertRedirects(resp, reverse("student-portal"))

        # POST / API admin endpoints are rejected with 403 Forbidden
        self.assertEqual(
            self.client.post(reverse("finalize-session")).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("recognize-attendance"),
                data=json.dumps({"image": image_data_url()}),
                content_type="application/json",
            ).status_code,
            403,
        )

    def test_finalize_session_marks_pending_students_absent_and_blocks_new_scans(self):
        student = self.make_student(name="Karan Mehta", roll="23CSE115")
        lecture = self._configure_lecture(1, time(9, 0), time(10, 0), time(9, 0), time(9, 15))
        self.client.get(reverse("mark-attendance") + f"?lecture={lecture.pk}")
        with patch("attendance.views.recognize_face", return_value=(student, 0.1)), patch(
            "django.utils.timezone.now", return_value=self._local_dt(9, 5)
        ):
            self.client.post(
                reverse("recognize-attendance"),
                data=json.dumps({"image": image_data_url(), "lecture_id": lecture.pk}),
                content_type="application/json",
            )
        record = Attendance.objects.get(student=student, date=timezone.localdate(), lecture=lecture)
        self.assertEqual(record.status, Attendance.Status.PENDING)

        resp = self.client.post(reverse("finalize-session"), {"lecture_id": lecture.pk, "next": reverse("dashboard")})
        self.assertRedirects(resp, reverse("dashboard"))
        record.refresh_from_db()
        self.assertEqual(record.status, Attendance.Status.ABSENT)

        with patch("attendance.views.recognize_face", return_value=(student, 0.1)):
            locked = self.client.post(
                reverse("recognize-attendance"),
                data=json.dumps({"image": image_data_url(), "lecture_id": lecture.pk}),
                content_type="application/json",
            )
        self.assertEqual(locked.status_code, 409)
        self.assertIn("finalized", locked.json()["message"])

    def test_database_error_returns_500_without_corrupting_attendance(self):
        student = self.make_student(name="Pooja Rao", roll="23CSE118")
        lecture = self._configure_lecture(1, time(9, 0), time(10, 0), time(9, 0), time(9, 15))
        self.client.get(reverse("mark-attendance") + f"?lecture={lecture.pk}")
        with patch("attendance.views.recognize_face", return_value=(student, 0.1)), patch(
            "attendance.views._apply_attendance_scan", side_effect=DatabaseError("Simulated DB failure")
        ):
            response = self.client.post(
                reverse("recognize-attendance"),
                data=json.dumps({"image": image_data_url(), "lecture_id": lecture.pk}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["attendance_marked"], False)
        self.assertIn("database error", response.json()["message"].lower())
        record = Attendance.objects.get(student=student, date=timezone.localdate(), lecture=lecture)
        self.assertEqual(record.status, Attendance.Status.ABSENT)
        self.assertIsNone(record.time)
