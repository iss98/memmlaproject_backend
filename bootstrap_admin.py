"""Run once with ADMIN_USERNAME, ADMIN_PASSWORD, ADMIN_NAME and Google credentials set."""

import os

import firebase_admin
from firebase_admin import auth, firestore

from app.main import username_email


def main():
    username = os.environ["ADMIN_USERNAME"].strip().lower()
    password = os.environ["ADMIN_PASSWORD"]
    display_name = os.getenv("ADMIN_NAME", "관리자")
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    email = username_email(username)
    user = auth.create_user(email=email, password=password, display_name=display_name)
    firestore.client().collection("users").document(user.uid).set({
        "username": username, "display_name": display_name, "role": "admin",
        "group_id": None, "group_ids": [],
    })
    print(f"관리자 계정을 만들었습니다: {username}")


if __name__ == "__main__":
    main()
