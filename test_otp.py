"""Test OTP verification flow."""
import sys
sys.path.insert(0, r'D:\Code\job tracker')

from app import create_app
from models import db

app = create_app()

with app.test_client() as client:
    with app.app_context():
        db.create_all()

        from models import User
        # Use a unique email to avoid duplicate constraint
        user = User(email='test2@example.com')
        user.set_password('password123')
        user.send_verification_otp()
        db.session.add(user)
        db.session.commit()
        print(f'User created: {user.email}, is_verified={user.is_verified}, otp={user.verification_otp!r}')

        # Test incorrect OTP
        print()
        print('=== Test: Incorrect OTP ===')
        resp = client.post('/verify-otp', data={'otp': '123456'}, follow_redirects=False)
        print(f'Status: {resp.status_code}, Location: {resp.headers.get("Location", "none")}')

        resp2 = client.post('/verify-otp', data={'otp': '123456'}, follow_redirects=True)
        print(f'After redirect - Status: {resp2.status_code}')
        data = resp2.get_data(as_text=True)
        print(f'Contains Incorrect OTP: {"Incorrect OTP" in data}')
        print(f'Contains expired: {"expired" in data.lower()}')

        # Test correct OTP
        print()
        print('=== Test: Correct OTP ===')
        correct_otp = user.verification_otp
        print(f'Correct OTP: {correct_otp}')
        resp3 = client.post('/verify-otp', data={'otp': correct_otp}, follow_redirects=False)
        print(f'Status: {resp3.status_code}, Location: {resp3.headers.get("Location", "none")}')

        if resp3.status_code == 302:
            print('Redirect to /dashboard - SUCCESS!')
            resp4 = client.get('/dashboard')
            print(f'Dashboard loaded: {resp4.status_code == 200}')
        else:
            resp5 = client.post('/verify-otp', data={'otp': correct_otp}, follow_redirects=True)
            print(f'After redirect - Status: {resp5.status_code}')

print()
print('Tests completed!')
