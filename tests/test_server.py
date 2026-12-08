import asyncio
import hashlib
import os
import secrets
import sys
import unittest
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import jwt
import pyotp
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Add server dir to sys.path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from app.config import settings
from app.database import get_db
from app.main import app
from app.models import (
    Admin,
    Base,
    Device,
    OTPRequest,
    Pairing,
    Session as PhotoSession,
    Setting,
    User,
    Wallet,
)
from app.security import (
    ALPHABET_31,
    WALLET_CODE_LENGTH,
    encrypt_str,
    gen_code,
    gen_ulid,
    hash_password,
    hmac_hash,
)


class PhotoboothServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(cls.engine)
        cls.TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)

        def override_get_db():
            db = cls.TestingSessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        cls.storage_tmp = TemporaryDirectory()
        cls.storage_patch = patch.object(settings, "STORAGE_DIR", cls.storage_tmp.name)
        cls.storage_patch.start()
        cls.client = TestClient(app)

        db = cls.TestingSessionLocal()
        try:
            # Default settings
            defaults = {
                "price_per_session_vnd": str(settings.DEFAULT_PRICE_PER_SESSION_VND),
                "max_sessions_per_pairing": str(settings.DEFAULT_MAX_SESSIONS_PER_PAIRING),
                "topup_min_vnd": str(settings.DEFAULT_TOPUP_MIN_VND),
                "topup_max_vnd": str(settings.DEFAULT_TOPUP_MAX_VND),
                "guest_retention_hours": str(settings.DEFAULT_GUEST_RETENTION_HOURS),
                "pairing_code_ttl_s": str(settings.DEFAULT_PAIRING_CODE_TTL_S),
                "pairing_idle_timeout_min": str(settings.DEFAULT_PAIRING_IDLE_TIMEOUT_MIN),
                "hold_ttl_min": str(settings.DEFAULT_HOLD_TTL_MIN),
                "otp_ttl_s": str(settings.DEFAULT_OTP_TTL_S),
                "direct_pay_ttl_min": str(settings.DEFAULT_DIRECT_PAY_TTL_MIN),
            }
            for k, v in defaults.items():
                db.add(Setting(key=k, value=v))

            # Seed test owner & staff admins
            cls.admin_user = "test_owner"
            cls.admin_pass = "secret123456"
            cls.totp_secret = pyotp.random_base32()
            cls.owner_admin = Admin(
                id=1,
                username=cls.admin_user,
                password_hash=hash_password(cls.admin_pass),
                totp_secret_enc=encrypt_str(cls.totp_secret),
                role="owner",
            )
            cls.staff_admin = Admin(
                id=2,
                username="test_staff",
                password_hash=hash_password(cls.admin_pass),
                totp_secret_enc=encrypt_str(pyotp.random_base32()),
                role="staff",
            )
            db.add_all([cls.owner_admin, cls.staff_admin])

            # Seed test device
            cls.device_id = "test_dev_01"
            cls.device_token = "device_test_secret_tok"
            db.add(
                Device(
                    id=cls.device_id,
                    name="Booth Test 1",
                    token_hash=hmac_hash(cls.device_token),
                    mode="online",
                )
            )
            db.commit()
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        app.dependency_overrides.pop(get_db, None)
        cls.storage_patch.stop()
        cls.storage_tmp.cleanup()
        cls.engine.dispose()

    def _login_user_email(self, email: str, otp_num: int = 654321):
        code_str = f"{otp_num:06d}"
        with (
            patch("app.routers.auth_routes.send_otp_email", new_callable=AsyncMock, return_value=True),
            patch("secrets.randbelow", return_value=otp_num),
        ):
            req_res = self.client.post("/api/v1/auth/otp/request", json={"email": email})
        self.assertEqual(req_res.status_code, 202, req_res.text)
        otp_id = req_res.json()["otp_id"]
        ver_res = self.client.post("/api/v1/auth/otp/verify", json={"otp_id": otp_id, "code": code_str})
        self.assertEqual(ver_res.status_code, 200, ver_res.text)
        return ver_res.json()

    def _make_admin_jwt(self, admin_id: int, username: str, role: str, exp_delta_seconds: int):
        now = datetime.now(timezone.utc)
        return jwt.encode(
            {
                "sub": str(admin_id),
                "username": username,
                "role": role,
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(seconds=exp_delta_seconds)).timestamp()),
                "aud": "photobooth_admin",
            },
            settings.JWT_SECRET,
            algorithm=settings.JWT_ALGORITHM,
        )

    def test_01_config_endpoint(self):
        """GET /api/v1/config returns system settings and business limits."""
        res = self.client.get("/api/v1/config")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["price_per_session_vnd"], 2000)
        self.assertEqual(data["max_sessions_per_pairing"], 3)
        self.assertEqual(data["topup"]["min_vnd"], 2000)
        self.assertIn("google", data["auth"]["providers"])

    def test_02_wallet_code_is_4_chars(self):
        """Wallet code generated for OTP users, Google users, missing codes, and direct-pay is always 4 chars."""
        # 1. New user via Email OTP
        auth_data = self._login_user_email("wallet4@example.com", otp_num=123456)
        headers = {"Authorization": f"Bearer {auth_data['access_token']}"}

        w_res = self.client.get("/api/v1/wallet", headers=headers)
        self.assertEqual(w_res.status_code, 200)
        w_data = w_res.json()
        code = w_data["wallet_code"]
        self.assertEqual(len(code), WALLET_CODE_LENGTH)
        self.assertEqual(len(code), 4)
        self.assertEqual(w_data["wallet_id"], code)
        self.assertTrue(all(ch in ALPHABET_31 for ch in code))

        # 2. Lookup via GET /api/v1/wallets/{code} and POST /api/v1/device/verify
        lookup_res = self.client.get(f"/api/v1/wallets/{code}")
        self.assertEqual(lookup_res.status_code, 200)
        self.assertEqual(lookup_res.json()["wallet_code"], code)

        dev_headers = {"Authorization": f"Bearer {self.device_token}"}
        verify_res = self.client.post("/api/v1/device/verify", headers=dev_headers, json={"wallet_code": code})
        self.assertEqual(verify_res.status_code, 200)
        self.assertEqual(verify_res.json()["wallet_code"], code)

        # 3. New user via Google Auth also gets a 4-char wallet code
        g_res = self.client.post("/api/v1/auth/google", json={"id_token": "mock_google_token_4char"})
        self.assertEqual(g_res.status_code, 200)
        g_headers = {"Authorization": f"Bearer {g_res.json()['access_token']}"}
        gw_res = self.client.get("/api/v1/wallet", headers=g_headers)
        self.assertEqual(gw_res.status_code, 200)
        g_code = gw_res.json()["wallet_code"]
        self.assertEqual(len(g_code), 4)
        self.assertTrue(all(ch in ALPHABET_31 for ch in g_code))

        # 4. Existing wallet with missing code gets auto-assigned a 4-char code
        db = self.TestingSessionLocal()
        try:
            u = db.query(User).filter(User.id == auth_data["user"]["id"]).first()
            u.wallet.code = None
            db.commit()
        finally:
            db.close()

        w_regen = self.client.get("/api/v1/wallet", headers=headers)
        self.assertEqual(w_regen.status_code, 200)
        self.assertEqual(len(w_regen.json()["wallet_code"]), 4)

        # 5. Direct-pay temporary wallet also gets a 4-char code
        dp_res = self.client.post("/api/v1/device/direct-pay", headers=dev_headers, json={"sessions": 1})
        self.assertEqual(dp_res.status_code, 201)
        db = self.TestingSessionLocal()
        try:
            temp_wallet = db.query(Wallet).filter(Wallet.temporary == True).order_by(Wallet.created_at.desc()).first()
            self.assertIsNotNone(temp_wallet)
            self.assertEqual(len(temp_wallet.code), 4)
        finally:
            db.close()

    def test_03_sepay_webhook_processing(self):
        """SePay webhook: auth check, idempotency, regex parsing, crediting PBI topup intent."""
        # 1. Invalid API Key
        res1 = self.client.post(
            "/api/v1/webhooks/sepay",
            headers={"Authorization": "Apikey wrong_key"},
            json={"id": 100, "transferAmount": 10000, "transferType": "in"},
        )
        self.assertEqual(res1.status_code, 401)

        # 2. User creates topup intent
        auth_data = self._login_user_email("topup@example.com", otp_num=223344)
        u_headers = {"Authorization": f"Bearer {auth_data['access_token']}"}
        self.client.post("/api/v1/me/terms", headers=u_headers, json={"version": "2026-11"})

        tp_res = self.client.post("/api/v1/topups", headers=u_headers, json={"mode": "amount", "amount_vnd": 10000})
        self.assertEqual(tp_res.status_code, 201, tp_res.text)
        ref_code = tp_res.json()["payment"]["transfer_content"]
        self.assertTrue(ref_code.startswith("PBI"))

        tx_id_1 = secrets.randbelow(1_000_000_000)
        webhook_payload = {
            "id": tx_id_1,
            "gateway": "MBBank",
            "transactionDate": "2026-11-15 10:30:00",
            "accountNumber": "0123456789",
            "subAccount": None,
            "code": ref_code,
            "content": f"{ref_code} nap tien photobooth",
            "transferType": "in",
            "description": "NGUYEN VAN A",
            "transferAmount": 10000,
            "referenceCode": "FT25015ABC123",
            "accumulated": 5000000,
        }
        res2 = self.client.post(
            "/api/v1/webhooks/sepay",
            headers={"Authorization": f"Apikey {settings.SEPAY_API_KEY}"},
            json=webhook_payload,
        )
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.json()["success"])

        # Verify balance: 10,000đ = 5 sessions
        w_check = self.client.get("/api/v1/wallet", headers=u_headers).json()
        self.assertEqual(w_check["balance_vnd"], 10000)
        self.assertEqual(w_check["sessions_available"], 5)
        self.assertEqual(w_check["leftover_vnd"], 0)

        # 3. Anti-duplicate: same SePay transaction ID resubmitted
        res_dup = self.client.post(
            "/api/v1/webhooks/sepay",
            headers={"Authorization": f"Apikey {settings.SEPAY_API_KEY}"},
            json=webhook_payload,
        )
        self.assertEqual(res_dup.status_code, 200)
        w_check_dup = self.client.get("/api/v1/wallet", headers=u_headers).json()
        self.assertEqual(w_check_dup["balance_vnd"], 10000)

        # 4. Messy lowercase content with spaces still matches PBI code
        tx_id_2 = secrets.randbelow(1_000_000_000)
        webhook_payload_messy = {
            "id": tx_id_2,
            "gateway": "MBBank",
            "transferType": "in",
            "code": None,
            "content": f"chuyen tien {ref_code[:3].lower()} {ref_code[3:].lower()} ung ho",
            "transferAmount": 1000,
            "referenceCode": "FT25015ABC124",
        }
        res_messy = self.client.post(
            "/api/v1/webhooks/sepay",
            headers={"Authorization": f"Apikey {settings.SEPAY_API_KEY}"},
            json=webhook_payload_messy,
        )
        self.assertEqual(res_messy.status_code, 200)
        w_check3 = self.client.get("/api/v1/wallet", headers=u_headers).json()
        self.assertEqual(w_check3["balance_vnd"], 11000)
        self.assertEqual(w_check3["sessions_available"], 5)
        self.assertEqual(w_check3["leftover_vnd"], 1000)

    def test_04_auth_otp_and_refresh_rotation(self):
        """Email OTP validation, wrong code handling, token issuance, and refresh token reuse revocation."""
        # 1. Invalid email rejected
        res_bad_email = self.client.post("/api/v1/auth/otp/request", json={"email": "not-an-email"})
        self.assertEqual(res_bad_email.status_code, 422)

        # 2. Valid email accepted
        with (
            patch("app.routers.auth_routes.send_otp_email", new_callable=AsyncMock, return_value=True),
            patch("secrets.randbelow", return_value=654321),
        ):
            res_otp = self.client.post("/api/v1/auth/otp/request", json={"email": "auth_test@example.com"})
        self.assertEqual(res_otp.status_code, 202)
        otp_id = res_otp.json()["otp_id"]

        # 3. Wrong code -> 400
        res_wrong = self.client.post("/api/v1/auth/otp/verify", json={"otp_id": otp_id, "code": "000000"})
        self.assertEqual(res_wrong.status_code, 400)
        self.assertEqual(res_wrong.json()["error"]["code"], "invalid_code")

        # 4. Correct code -> login & token issue
        res_auth = self.client.post("/api/v1/auth/otp/verify", json={"otp_id": otp_id, "code": "654321"})
        self.assertEqual(res_auth.status_code, 200)
        refresh_tok_1 = res_auth.json()["refresh_token"]

        # 5. Rotate refresh token
        res_refresh = self.client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_tok_1})
        self.assertEqual(res_refresh.status_code, 200)
        refresh_tok_2 = res_refresh.json()["refresh_token"]
        self.assertNotEqual(refresh_tok_1, refresh_tok_2)

        # 6. TOKEN REUSE DETECTED
        res_reuse = self.client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_tok_1})
        self.assertEqual(res_reuse.status_code, 401)
        self.assertEqual(res_reuse.json()["error"]["code"], "token_reuse_detected")

    def test_05_device_shooting_hold_and_complete_cycle(self):
        """Pi verifies 4-char wallet code -> opens session -> holds 2000đ -> uploads media -> completes -> deducts."""
        auth_data = self._login_user_email("shooter@example.com", otp_num=334455)
        u_headers = {"Authorization": f"Bearer {auth_data['access_token']}"}

        # Credit 2000đ to user wallet
        db = self.TestingSessionLocal()
        try:
            u = db.query(User).filter(User.id == auth_data["user"]["id"]).first()
            u.wallet.balance_vnd = 2000
            dev = db.query(Device).filter(Device.id == self.device_id).first()
            dev.mode = "online"
            w_code = u.wallet.code
            db.commit()
        finally:
            db.close()

        self.assertEqual(len(w_code), 4)
        dev_headers = {"Authorization": f"Bearer {self.device_token}"}

        # 1. Verify wallet code (must NOT deduct money)
        v_res = self.client.post("/api/v1/device/verify", headers=dev_headers, json={"wallet_code": w_code})
        self.assertEqual(v_res.status_code, 200)
        self.assertEqual(v_res.json()["available_vnd"], 2000)
        self.assertEqual(v_res.json()["sessions_available"], 1)

        # 2. Pi opens session with 4-char wallet code
        open_res = self.client.post(
            "/api/v1/device/sessions",
            headers=dev_headers,
            json={
                "client_session_id": "client_ses_uuid_1",
                "source": {"type": "wallet_code", "code": w_code},
                "layout": "strip",
                "filter": "cat",
            },
        )
        self.assertEqual(open_res.status_code, 201)
        sess_data = open_res.json()
        sess_id = sess_data["session_id"]
        self.assertEqual(sess_data["hold_vnd"], 2000)

        # Check wallet: balance is still 2000, held is 2000, available is 0
        w_after_hold = self.client.get("/api/v1/wallet", headers=u_headers).json()
        self.assertEqual(w_after_hold["balance_vnd"], 2000)
        self.assertEqual(w_after_hold["held_vnd"], 2000)
        self.assertEqual(w_after_hold["available_vnd"], 0)

        # 3. Pi attempts opening a 2nd session -> insufficient balance (402)
        open_fail = self.client.post(
            "/api/v1/device/sessions",
            headers=dev_headers,
            json={
                "client_session_id": "client_ses_uuid_2",
                "source": {"type": "wallet_code", "code": w_code},
            },
        )
        self.assertEqual(open_fail.status_code, 402)
        self.assertEqual(open_fail.json()["error"]["code"], "insufficient_balance")

        # 4. Upload required media (strip + 4 shots)
        dummy_img = b"\xFF\xD8\xFF\xE0\x00\x10JFIF" + b"\x00" * 100
        img_sha = hashlib.sha256(dummy_img).hexdigest()
        for kind in ["strip", "shot_1", "shot_2", "shot_3", "shot_4"]:
            up_res = self.client.put(
                f"/api/v1/device/sessions/{sess_id}/media/{kind}",
                headers={
                    **dev_headers,
                    "Content-Type": "image/jpeg",
                    "X-Content-SHA256": img_sha,
                },
                content=dummy_img,
            )
            self.assertEqual(up_res.status_code, 200)
            self.assertTrue(up_res.json()["stored"])

        # 5. Complete session
        complete_res = self.client.post(
            f"/api/v1/device/sessions/{sess_id}/complete",
            headers=dev_headers,
            json={
                "layout": "strip",
                "filter": "cat",
                "shots": 4,
                "media": [{"kind": "strip", "bytes": len(dummy_img), "sha256": img_sha}],
            },
        )
        self.assertEqual(complete_res.status_code, 200)
        comp_data = complete_res.json()
        self.assertEqual(comp_data["status"], "completed")
        self.assertEqual(comp_data["charged_vnd"], 2000)
        self.assertIn("/d/", comp_data["share_url"])

        # Verify wallet balance is now 0
        w_final = self.client.get("/api/v1/wallet", headers=u_headers).json()
        self.assertEqual(w_final["balance_vnd"], 0)
        self.assertEqual(w_final["held_vnd"], 0)
        self.assertEqual(w_final["available_vnd"], 0)

    def test_06_admin_login_and_operations(self):
        """Admin 2FA login, stats retrieval, and device mode switch."""
        totp = pyotp.TOTP(self.totp_secret)
        code = totp.now()

        login_res = self.client.post(
            "/api/v1/admin/login",
            json={
                "username": self.admin_user,
                "password": self.admin_pass,
                "totp_code": code,
            },
        )
        self.assertEqual(login_res.status_code, 200)
        admin_token = login_res.json()["token"]
        headers = {"Authorization": f"Bearer {admin_token}"}

        stats_res = self.client.get("/api/v1/admin/stats", headers=headers)
        self.assertEqual(stats_res.status_code, 200)
        self.assertEqual(stats_res.json()["role"], "owner")

        dev_res = self.client.post(f"/api/v1/admin/devices/{self.device_id}/mode?mode=maintenance", headers=headers)
        self.assertEqual(dev_res.status_code, 200)
        self.assertEqual(dev_res.json()["mode"], "maintenance")

        hb_res = self.client.post(
            "/api/v1/device/heartbeat",
            headers={"Authorization": f"Bearer {self.device_token}"},
            json={"state": "BAO_TRI", "cpu_temp_c": 50.0},
        )
        self.assertEqual(hb_res.status_code, 200)
        self.assertEqual(hb_res.json()["mode"], "maintenance")

    def test_07_pairing_shortfall_and_library_flow(self):
        """User pairing with machine, exact shortfall VietQR, completion and HMAC signed URLs."""
        db = self.TestingSessionLocal()
        try:
            dev = db.query(Device).filter(Device.id == self.device_id).first()
            dev.mode = "online"
            db.query(Pairing).filter(
                Pairing.device_id == self.device_id,
                Pairing.status.in_(["claimed", "awaiting_payment", "ready", "in_use"]),
            ).update({Pairing.status: "finished"})
            db.commit()
        finally:
            db.close()

        auth_data = self._login_user_email("pairing@example.com", otp_num=112233)
        user_headers = {"Authorization": f"Bearer {auth_data['access_token']}"}

        self.client.post("/api/v1/me/terms", headers=user_headers, json={"version": "2026-11"})

        db = self.TestingSessionLocal()
        try:
            user_obj = db.query(User).filter(User.id == auth_data["user"]["id"]).first()
            user_obj.wallet.balance_vnd = 1000
            db.commit()
        finally:
            db.close()

        dev_headers = {"Authorization": f"Bearer {self.device_token}"}
        pc_res = self.client.post("/api/v1/device/pairing-codes", headers=dev_headers)
        self.assertEqual(pc_res.status_code, 200)
        pair_code = pc_res.json()["code"]

        claim_res = self.client.post(
            "/api/v1/pairings",
            headers=user_headers,
            json={"method": "code", "code": pair_code},
        )
        self.assertEqual(claim_res.status_code, 201)
        pairing_id = claim_res.json()["id"]

        # 2 sessions (4,000đ), wallet has 1,000đ -> shortfall is 3,000đ
        plan_res = self.client.post(f"/api/v1/pairings/{pairing_id}/plan", headers=user_headers, json={"sessions": 2})
        self.assertEqual(plan_res.status_code, 200)
        plan_data = plan_res.json()
        self.assertEqual(plan_data["status"], "awaiting_payment")
        self.assertEqual(plan_data["shortfall_vnd"], 3000)
        topup_ref = plan_data["topup"]["payment"]["transfer_content"]
        self.assertTrue(topup_ref.startswith("PBI"))

        sp_res = self.client.post(
            "/api/v1/webhooks/sepay",
            headers={"Authorization": f"Apikey {settings.SEPAY_API_KEY}"},
            json={
                "id": secrets.randbelow(1_000_000_000),
                "transferType": "in",
                "code": topup_ref,
                "transferAmount": 3000,
            },
        )
        self.assertEqual(sp_res.status_code, 200)

        p_check = self.client.get(f"/api/v1/pairings/{pairing_id}", headers=user_headers).json()
        self.assertEqual(p_check["status"], "ready")

        open_res = self.client.post(
            "/api/v1/device/sessions",
            headers=dev_headers,
            json={
                "client_session_id": "ses_plan_1",
                "source": {"type": "pairing", "id": pairing_id},
                "layout": "strip",
            },
        )
        self.assertEqual(open_res.status_code, 201)
        p_sess_id = open_res.json()["session_id"]

        dummy_img = b"\xFF\xD8\xFF\xE0\x00\x10JFIF" + b"\x01" * 80
        img_sha = hashlib.sha256(dummy_img).hexdigest()
        for kind in ["strip", "shot_1", "shot_2", "shot_3", "shot_4"]:
            self.client.put(
                f"/api/v1/device/sessions/{p_sess_id}/media/{kind}",
                headers={**dev_headers, "Content-Type": "image/jpeg", "X-Content-SHA256": img_sha},
                content=dummy_img,
            )

        comp_res = self.client.post(
            f"/api/v1/device/sessions/{p_sess_id}/complete",
            headers=dev_headers,
            json={
                "layout": "strip",
                "shots": 4,
                "media": [{"kind": "strip", "bytes": len(dummy_img), "sha256": img_sha}],
            },
        )
        self.assertEqual(comp_res.status_code, 200)
        self.assertEqual(comp_res.json()["owner"], "user")
        self.assertEqual(comp_res.json()["remaining_sessions"], 1)

        lib_res = self.client.get("/api/v1/library", headers=user_headers)
        self.assertEqual(lib_res.status_code, 200)
        first_item = lib_res.json()["items"][0]

        det_res = self.client.get(f"/api/v1/library/{first_item['id']}", headers=user_headers)
        self.assertEqual(det_res.status_code, 200)
        signed_url = det_res.json()["media"][0]["url"]

        # Extract relative path + query for TestClient
        from urllib.parse import urlsplit
        parsed = urlsplit(signed_url)
        rel_url = f"{parsed.path}?{parsed.query}"

        get_media_res = self.client.get(rel_url)
        self.assertEqual(get_media_res.status_code, 200)
        self.assertEqual(get_media_res.headers["content-type"], "image/jpeg")

        tampered_url = rel_url.replace("sig=", "sig=tampered_hex_")
        bad_sig_res = self.client.get(tampered_url)
        self.assertEqual(bad_sig_res.status_code, 403)
        self.assertEqual(bad_sig_res.json()["error"]["code"], "signature_invalid")

    def test_08_background_worker_cleanup(self):
        """Worker releases expired holds."""
        from app.worker import run_cleanup_cycle

        w_id = gen_ulid("wal_")
        sess_id = gen_ulid("ses_")
        past_time = datetime.now(timezone.utc) - timedelta(minutes=20)

        db = self.TestingSessionLocal()
        try:
            w = Wallet(id=w_id, kind="guest", code=gen_code(4), balance_vnd=2000, held_vnd=2000)
            db.add(w)
            db.flush()

            sess = PhotoSession(
                id=sess_id,
                wallet_id=w.id,
                device_id=self.device_id,
                status="started",
                hold_expires_at=past_time,
                created_at=past_time,
            )
            db.add(sess)
            db.commit()
        finally:
            db.close()

        with patch("app.worker.SessionLocal", self.TestingSessionLocal):
            asyncio.run(run_cleanup_cycle())

        db2 = self.TestingSessionLocal()
        try:
            db_w = db2.query(Wallet).filter(Wallet.id == w_id).first()
            db_sess = db2.query(PhotoSession).filter(PhotoSession.id == sess_id).first()
            self.assertEqual(db_w.held_vnd, 0)
            self.assertEqual(db_sess.status, "expired")
        finally:
            db2.close()

    def test_09_html_portals(self):
        """Test rendering of public and authenticated HTML web interfaces."""
        r_guest = self.client.get("/guest")
        self.assertEqual(r_guest.status_code, 200)
        self.assertIn("Ví Khách Không Cần App", r_guest.text)
        self.assertIn("4 ký tự", r_guest.text)

        r_login = self.client.get("/admin/login")
        self.assertEqual(r_login.status_code, 200)
        self.assertIn("Đăng Nhập Quản Trị", r_login.text)

        valid_token = self._make_admin_jwt(1, self.admin_user, "owner", exp_delta_seconds=1800)
        r_dash = self.client.get("/admin", cookies={"admin_session": valid_token})
        self.assertEqual(r_dash.status_code, 200)
        self.assertIn("Bảng Điều Khiển Quản Trị", r_dash.text)
        self.assertIn("adminFetch(", r_dash.text)
        self.assertIn("/admin/login?expired=1", r_dash.text)

        r_expired = self.client.get("/d/non_existent_token")
        self.assertEqual(r_expired.status_code, 404)
        self.assertIn("hết hạn", r_expired.text.lower())

    def test_10_admin_session_expired_redirects_to_login(self):
        """Expired or missing admin session must redirect to /admin/login instead of showing errors."""
        expired_token = self._make_admin_jwt(1, self.admin_user, "owner", exp_delta_seconds=-60)
        valid_owner_token = self._make_admin_jwt(1, self.admin_user, "owner", exp_delta_seconds=1800)
        valid_staff_token = self._make_admin_jwt(2, "test_staff", "staff", exp_delta_seconds=1800)

        # Fresh client without leftover cookies from earlier tests
        anon_client = TestClient(app)

        # 1. GET /admin without cookie -> 303 redirect to /admin/login
        r_no_cookie = anon_client.get("/admin", follow_redirects=False)
        self.assertEqual(r_no_cookie.status_code, 303)
        self.assertEqual(r_no_cookie.headers["location"], "/admin/login")

        # 2. GET /admin with EXPIRED cookie -> 303 redirect to /admin/login?expired=1 & loads login page
        r_exp = anon_client.get("/admin", cookies={"admin_session": expired_token}, follow_redirects=False)
        self.assertEqual(r_exp.status_code, 303)
        self.assertEqual(r_exp.headers["location"], "/admin/login?expired=1")
        r_exp_followed = anon_client.get("/admin", cookies={"admin_session": expired_token}, follow_redirects=True)
        self.assertEqual(r_exp_followed.status_code, 200)
        self.assertIn("Đăng Nhập Quản Trị", r_exp_followed.text)

        # 3. GET /admin with INVALID/tampered cookie -> 303 redirect to /admin/login?expired=1
        r_bad = anon_client.get("/admin", cookies={"admin_session": "invalid.jwt.token"}, follow_redirects=False)
        self.assertEqual(r_bad.status_code, 303)
        self.assertEqual(r_bad.headers["location"], "/admin/login?expired=1")

        # 4. GET /admin/devices/{id}/display with EXPIRED cookie -> 303 redirect to /admin/login?expired=1 (NOT 401 JSON!)
        r_disp_exp = anon_client.get(
            f"/admin/devices/{self.device_id}/display",
            cookies={"admin_session": expired_token},
            follow_redirects=False,
        )
        self.assertEqual(r_disp_exp.status_code, 303)
        self.assertEqual(r_disp_exp.headers["location"], "/admin/login?expired=1")
        r_disp_followed = anon_client.get(
            f"/admin/devices/{self.device_id}/display",
            cookies={"admin_session": expired_token},
            follow_redirects=True,
        )
        self.assertEqual(r_disp_followed.status_code, 200)
        self.assertIn("Đăng Nhập Quản Trị", r_disp_followed.text)

        # 5. GET /admin/devices/{id}/display with valid staff cookie -> 403 Forbidden
        r_disp_staff = anon_client.get(
            f"/admin/devices/{self.device_id}/display",
            cookies={"admin_session": valid_staff_token},
            follow_redirects=False,
        )
        self.assertEqual(r_disp_staff.status_code, 403)

        # 6. GET /admin/devices/{id}/display with valid owner cookie -> 200 OK & contains 401 redirect handler
        r_disp_owner = anon_client.get(
            f"/admin/devices/{self.device_id}/display",
            cookies={"admin_session": valid_owner_token},
            follow_redirects=False,
        )
        self.assertEqual(r_disp_owner.status_code, 200)
        self.assertIn("/admin/login?expired=1", r_disp_owner.text)

        # 7. Browser navigation to /api/v1/admin/export/csv with expired cookie -> 303 redirect to /admin/login?expired=1
        r_csv_exp = anon_client.get(
            "/api/v1/admin/export/csv",
            cookies={"admin_session": expired_token},
            headers={"Accept": "text/html,application/xhtml+xml"},
            follow_redirects=False,
        )
        self.assertEqual(r_csv_exp.status_code, 303)
        self.assertEqual(r_csv_exp.headers["location"], "/admin/login?expired=1")

        # 8. API fetch to /api/v1/admin/stats with expired cookie -> 401 (caught by adminFetch -> redirect)
        r_api_exp = anon_client.get("/api/v1/admin/stats", cookies={"admin_session": expired_token})
        self.assertEqual(r_api_exp.status_code, 401)


if __name__ == "__main__":
    unittest.main()
