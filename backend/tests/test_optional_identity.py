import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.api.deps import get_optional_user


class TestOptionalIdentity(unittest.IsolatedAsyncioTestCase):
    async def test_guest_and_revoked_credentials(self):
        redis = AsyncMock()
        self.assertIsNone(await get_optional_user(None, redis))
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="fixture")
        with patch("app.api.deps.decode_access_token", return_value={"jti": "j", "sub": "u"}):
            redis.exists.return_value = True
            self.assertIsNone(await get_optional_user(credentials, redis))
            redis.exists.return_value = False
            with patch("app.api.deps.get_user_by_id", new_callable=AsyncMock) as lookup:
                self.assertIs(await get_optional_user(credentials, redis), lookup.return_value)
                lookup.assert_awaited_once_with(redis, "u")
                lookup.side_effect = HTTPException(503)
                with self.assertRaises(HTTPException) as error:
                    await get_optional_user(credentials, redis)
                self.assertEqual(error.exception.status_code, 503)
