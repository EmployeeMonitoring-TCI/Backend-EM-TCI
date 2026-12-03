from models import User


def user_to_api_dict(user: User) -> dict:
    data = dict(user.extra_data or {})
    data.update(
        {
            "uid": user.uid or user.id,
            "employeeId": user.employee_id or "",
            "fullName": user.full_name or "",
            "email": user.email or "",
            "phone": user.phone or "",
            "phoneNumber": user.phone or "",
            "role": user.role or "",
            "departmentId": user.department_id or "",
            "status": user.status or "",
            "face_registered": bool(user.face_registered),
            "isPhoneVerified": bool(user.is_phone_verified),
        }
    )
    if user.created_at:
        data["createdAt"] = user.created_at
    if user.approved_at:
        data["approvedAt"] = user.approved_at
    if user.verified_at:
        data["verifiedAt"] = user.verified_at
    return data
