from hashlib import sha256
from io import BytesIO
from unittest import IsolatedAsyncioTestCase

import jwt
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import SESSION_PRICE_KEY, get_db, migrate_shared_session_price
from app.main import app
from app.models import Admin, Base, Device, DeviceDisplayConfig, Setting, User, Wallet
from app.security import create_access_token, hmac_hash


class DeviceDisplayTests(IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        self.sessions = sessions
        with sessions() as db:
            db.add_all([
                Admin(id=1, username="owner", role="owner", password_hash="unused", totp_secret_enc=b""),
                Admin(id=2, username="staff", role="staff", password_hash="unused", totp_secret_enc=b""),
                Device(id="a", token_hash=hmac_hash("token-a")),
                Device(id="b", token_hash=hmac_hash("token-b")),
                Setting(key=SESSION_PRICE_KEY, value="2000"),
                User(id="test-user"),
                Wallet(id="wallet-test", code="TESTCODE", kind="user", user_id="test-user", balance_vnd=12000),
            ])
            db.commit()

        async def test_db():
            with sessions() as db:
                yield db

        app.dependency_overrides[get_db] = test_db
        self.addCleanup(app.dependency_overrides.pop, get_db)
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")
        self.addAsyncCleanup(self.client.aclose)
        self.endpoint = "/api/v1/admin/devices/a/config"
        self.owner = self.admin_header(1)
        self.staff = self.admin_header(2)
        self.device = {"Authorization": "Bearer token-a"}
        self.mobile = {"Authorization": f"Bearer {create_access_token({'sub': 'test-user'})}"}

    def admin_header(self, admin_id):
        token = jwt.encode(
            {"sub": str(admin_id), "aud": "photobooth_admin"},
            settings.JWT_SECRET,
            algorithm=settings.JWT_ALGORITHM,
        )
        return {"Authorization": f"Bearer {token}"}

    async def test_permissions_version_and_device_scope(self):
        config_path = "/api/v1/device/config"
        body = {"display": {"booth_name": "Booth A"}}
        self.assertEqual((await self.client.get(config_path)).status_code, 401)
        self.assertEqual((await self.client.get(self.endpoint, headers=self.device)).status_code, 401)
        self.assertEqual((await self.client.put(self.endpoint, json=body, headers=self.staff)).status_code, 403)
        self.assertEqual((await self.client.get(self.endpoint, headers=self.owner)).json()["version"], 1)
        self.assertEqual((await self.client.put(self.endpoint, json=body, headers=self.owner)).json()["version"], 2)
        self.assertEqual((await self.client.put(self.endpoint, json=body, headers=self.owner)).json()["version"], 2)
        body["display"]["booth_name"] = "Cổng chính"
        body["display"]["welcome_text"] = 'Chào bạn <3 "Photobooth"'
        body["pricing"] = {"price_per_session_vnd": 5000}
        self.assertEqual((await self.client.put(self.endpoint, json=body, headers=self.owner)).json()["version"], 4)
        self.assertEqual(
            (await self.client.get(config_path + "?device_id=b", headers=self.device)).json()["display"]["booth_name"],
            "Cổng chính",
        )
        self.assertEqual(
            (await self.client.get(config_path, headers={"Authorization": "Bearer token-b"})).json()["version"], 2
        )
        page = await self.client.get("/admin/devices/a/display", headers=self.owner)
        self.assertEqual(page.status_code, 200)
        self.assertIn('value="Cổng chính"', page.text)
        self.assertIn('value="Chào bạn &lt;3 &#34;Photobooth&#34;"', page.text)
        self.assertIn('value="5000"', page.text)

    async def test_assets_validation_and_old_heartbeat(self):
        endpoint = "/api/v1/admin/assets"
        fake_file = {"file": ("logo.png", b"broken", "image/png")}
        self.assertEqual((await self.client.post(endpoint, files=fake_file, headers=self.staff)).status_code, 403)
        self.assertEqual((await self.client.post(endpoint, files=fake_file, headers=self.owner)).status_code, 422)
        data = BytesIO()
        Image.new("RGBA", (12, 8), (0, 0, 0, 0)).save(data, format="PNG")
        result = (await self.client.post(
            endpoint, files={"file": ("ignored.txt", data.getvalue(), "text/plain")}, headers=self.owner
        ))
        self.assertEqual(result.status_code, 201)
        asset = result.json()
        self.assertEqual((await self.client.put(
            self.endpoint, json={"display": {"booth_name": "  "}}, headers=self.owner
        )).status_code, 422)
        response = (await self.client.put(
            self.endpoint, json={"display": {"logo": asset["asset_id"]}}, headers=self.owner
        ))
        self.assertEqual(response.json()["display"]["logo"], asset)
        page = await self.client.get("/admin/devices/a/display", headers=self.owner)
        self.assertIn(f'src="{asset["url"]}"', page.text)
        downloaded = (await self.client.get("/media/device-assets/" + asset["asset_id"]))
        self.assertEqual(downloaded.headers["content-type"], "image/png")
        self.assertEqual(sha256(downloaded.content).hexdigest(), asset["sha256"])
        self.assertEqual(len(downloaded.content), asset["bytes"])
        heartbeat = (await self.client.post(
            "/api/v1/device/heartbeat",
            json={"state": "idle", "cpu_temp_c": None, "disk_free_mb": None, "camera_ok": True, "app_version": "1"},
            headers=self.device,
        ))
        self.assertEqual(heartbeat.status_code, 200)
        self.assertIn("price_per_session_vnd", heartbeat.json()["config"])

    async def test_direct_payment_keeps_purchased_price_and_count(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        config = {"display": {}, "pricing": {"price_per_session_vnd": 5000}}
        bad_config = {"display": {}, "pricing": {"price_per_session_vnd": True}}
        invalid = await self.client.put(self.endpoint, json=bad_config, headers=self.owner)
        self.assertEqual(invalid.status_code, 422)
        for version in (2, 2):
            saved = await self.client.put(self.endpoint, json=config, headers=self.owner)
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.json()["version"], version)
        current = await self.client.get("/api/v1/device/config", headers=self.device)
        self.assertEqual(current.json()["pricing"], config["pricing"])
        wallet = await self.client.get("/api/v1/wallet", headers=self.mobile)
        self.assertEqual(wallet.json()["price_per_session_vnd"], 5000)
        self.assertEqual(wallet.json()["sessions_available"], 2)
        self.assertEqual(wallet.headers["cache-control"], "no-store")
        self.assertEqual((await self.client.get("/api/v1/config")).json()["price_per_session_vnd"], 5000)
        verified = await self.client.post(
            "/api/v1/device/verify", json={"wallet_code": "TESTCODE"}, headers=self.device
        )
        self.assertEqual(verified.json()["price_per_session_vnd"], 5000)
        wallet_shot = await self.client.post(
            "/api/v1/device/sessions", headers=self.device,
            json={"client_session_id": "wallet-shot", "source": {"type": "wallet_code", "code": "TESTCODE"}},
        )
        self.assertEqual(wallet_shot.json()["hold_vnd"], 5000)

        base = "/api/v1/device"
        created = await self.client.post(
            f"{base}/direct-pay", json={"sessions": 2, "amount_vnd": 1}, headers=self.device
        )
        self.assertEqual(created.status_code, 201)
        intent = created.json()
        self.assertEqual(intent["amount_vnd"], 10000)
        self.assertIn("540510000", intent["qr_payload"])

        config["pricing"]["price_per_session_vnd"] = 9000
        saved = await self.client.put(self.endpoint, json=config, headers=self.owner)
        self.assertEqual(saved.json()["version"], 3)

        for tx_id in (101, 102):
            result = await self.client.post(
                "/api/v1/webhooks/sepay",
                json={"id": tx_id, "transferAmount": 5000, "code": intent["transfer_content"]},
                headers={"Authorization": f"Apikey {settings.SEPAY_API_KEY}"},
            )
            self.assertEqual(result.status_code, 200)
            poll = await self.client.get(f"{base}/direct-pay/{intent['id']}", headers=self.device)
            self.assertEqual(poll.json()["status"], "pending" if tx_id == 101 else "paid")

        request = {"client_session_id": "test-direct", "source": {"type": "direct_pay", "id": intent["id"]}}
        wrong_device = await self.client.post(
            f"{base}/sessions", json=request, headers={"Authorization": "Bearer token-b"}
        )
        self.assertEqual(wrong_device.status_code, 409)

        with TemporaryDirectory() as storage, patch.object(settings, "STORAGE_DIR", storage):
            for remaining in (1, 0):
                request["client_session_id"] = f"test-direct-{remaining}"
                opened = await self.client.post(f"{base}/sessions", json=request, headers=self.device)
                self.assertEqual(opened.status_code, 201)
                self.assertEqual(opened.json()["hold_vnd"], 5000)
                session_path = f"{base}/sessions/{opened.json()['session_id']}"
                for kind in ("strip", "shot_1", "shot_2", "shot_3", "shot_4"):
                    upload = await self.client.put(
                        f"{session_path}/media/{kind}", content=b"test-image", headers=self.device
                    )
                    self.assertEqual(upload.status_code, 200)
                completed = await self.client.post(
                    f"{session_path}/complete", json={"media": []}, headers=self.device
                )
                self.assertEqual(completed.status_code, 200)
                self.assertEqual(completed.json()["charged_vnd"], 5000)
                self.assertEqual(completed.json()["remaining_sessions"], remaining)

        exhausted = await self.client.post(f"{base}/sessions", json=request, headers=self.device)
        self.assertEqual(exhausted.json()["error"]["code"], "no_sessions_left")
        new_sale = await self.client.post(f"{base}/direct-pay", json={"sessions": 3}, headers=self.device)
        self.assertEqual(new_sale.json()["amount_vnd"], 27000)


    async def test_price_migration_preserves_prior_admin_price(self):
        with self.sessions() as db:
            db.add(DeviceDisplayConfig(
                device_id="a", display={}, price_per_session_vnd=3000,
            ))
            db.commit()
            migrate_shared_session_price(db)
            db.commit()
        wallet = await self.client.get("/api/v1/wallet", headers=self.mobile)
        self.assertEqual(wallet.json()["price_per_session_vnd"], 3000)

        updated = await self.client.patch(
            "/api/v1/admin/settings", json={SESSION_PRICE_KEY: "4000"}, headers=self.owner
        )
        self.assertEqual(updated.status_code, 200)
        with self.sessions() as db:
            migrate_shared_session_price(db)
            db.commit()
        wallet = await self.client.get("/api/v1/wallet", headers=self.mobile)
        self.assertEqual(wallet.json()["price_per_session_vnd"], 4000)

    async def test_waiting_clients_receive_admin_price_change(self):
        import asyncio

        pi = asyncio.create_task(self.client.get(
            "/api/v1/device/config?since_version=1&wait=5", headers=self.device
        ))
        mobile = asyncio.create_task(self.client.get(
            "/api/v1/wallet?since_price_vnd=2000&wait=5", headers=self.mobile
        ))
        try:
            await asyncio.sleep(0.1)
            self.assertFalse(pi.done())
            self.assertFalse(mobile.done())
            changed = await self.client.put(
                self.endpoint, headers=self.owner,
                json={"display": {}, "pricing": {"price_per_session_vnd": 3000}},
            )
            self.assertEqual(changed.status_code, 200)
            pi_result, mobile_result = await asyncio.wait_for(asyncio.gather(pi, mobile), timeout=2)
            self.assertEqual(pi_result.json()["pricing"]["price_per_session_vnd"], 3000)
            self.assertEqual(mobile_result.json()["price_per_session_vnd"], 3000)

            unchanged = await self.client.get(
                "/api/v1/wallet?since_price_vnd=3000&wait=1", headers=self.mobile
            )
            self.assertEqual(unchanged.status_code, 200)
            self.assertEqual(unchanged.json()["price_per_session_vnd"], 3000)
        finally:
            for task in (pi, mobile):
                if not task.done():
                    task.cancel()
            await asyncio.gather(pi, mobile, return_exceptions=True)

    async def test_expired_share_only_purges_guest_photos(self):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from app.models import Media, Session as PhotoSession
        from app.worker import run_cleanup_cycle

        now = datetime.now(timezone.utc)
        with TemporaryDirectory() as storage:
            user_file = Path(storage) / "user.jpg"
            guest_file = Path(storage) / "guest.jpg"
            with self.sessions() as db:
                for owner, path in (("test-user", user_file), (None, guest_file)):
                    path.write_bytes(b"test-image")
                    db.add(PhotoSession(
                        id=path.stem, device_id="a", wallet_id="wallet-test", user_id=owner,
                        status="completed", completed_at=now - timedelta(hours=25),
                        share_token=f"{path.stem}-share",
                        share_expires_at=now - timedelta(hours=1),
                        media=[Media(
                            id=f"{path.stem}-media", kind="strip", content_type="image/jpeg",
                            bytes=10, sha256=sha256(b"test-image").hexdigest(), storage_key=str(path),
                        )],
                    ))
                db.commit()

            with patch("app.worker.SessionLocal", self.sessions):
                await run_cleanup_cycle()
            self.assertTrue(user_file.is_file())
            self.assertFalse(guest_file.exists())
            with self.sessions() as db:
                self.assertIsNone(db.get(PhotoSession, "user").deleted_at)
                self.assertIsNone(db.get(Media, "user-media").deleted_at)
                self.assertIsNotNone(db.get(PhotoSession, "guest").deleted_at)
            admin_list = await self.client.get("/api/v1/admin/sessions", headers=self.owner)
            photo_sessions = {row["id"]: row for row in admin_list.json()["sessions"]}
            self.assertEqual(photo_sessions["user"]["media_count"], 1)
            self.assertIsNone(photo_sessions["user"]["share_url"])
            self.assertTrue(photo_sessions["user"]["share_expired"])
            self.assertEqual(photo_sessions["guest"]["media_count"], 0)
            public_share = await self.client.get("/shares/user-share")
            self.assertEqual(public_share.status_code, 404)
