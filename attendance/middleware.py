"""Middleware ensuring student portal sessions can never access admin portal routes."""
from django.contrib import messages
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect


class StudentPortalIsolationMiddleware:
    """Block active Student Portal sessions from accessing any admin, staff, or Django Admin route."""

    STUDENT_ALLOWED_PREFIXES = (
        "/student-portal/",
        "/static/",
        "/manus-routes.json",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        student_id = request.session.get("student_portal_id")
        if student_id:
            path = request.path
            if not any(path.startswith(prefix) for prefix in self.STUDENT_ALLOWED_PREFIXES):
                is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", "")
                if is_ajax or request.method != "GET":
                    return JsonResponse(
                        {"detail": "Access denied. Students cannot access the Admin Portal."},
                        status=403,
                    )
                messages.error(request, "Access denied: students cannot access the Admin Portal.")
                return redirect("student-portal")

        if request.user.is_authenticated and not request.user.is_staff:
            if request.path.startswith(("/dashboard/", "/students/", "/attendance/", "/settings/", "/admin/")):
                return HttpResponseForbidden("Access denied: administrator privileges are required.")

        return self.get_response(request)
