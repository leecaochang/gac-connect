"""Client version header: default value, override, signature invariance, and SMS refusal handling."""
import asyncio
import json
import logging
import time
from unittest.mock import AsyncMock, Mock

import pytest

from gac_connect.client import GacClient
from gac_connect.const import APP_VERSION, ERR_SMS_SEND_FAILED
from gac_connect.errors import CaptchaError, LoginError
from gac_connect.limits import Limiter
from gac_connect.signing import IOV_FIELDS, MAIN_FIELDS, sign
from test_offline import _FakeHttp, _FakeResp

PUZZLE = {
    "code": "0000",
    "success": True,
    "data": {
        "captchaType": "blockPuzzle",
        "secretKey": "K" * 32 + "@DS@" + "I" * 16,
        "token": "tok",
        "originalImageBase64": "",
        "jigsawImageBase64": "",
        "wordList": None,
    },
}
CHECK = {"code": "0000", "success": True, "data": {"result": True}}
STATUS = {"success": True, "data": {"results": [{}], "online": "1"}}
SEND_REFUSED = {
    "code": ERR_SMS_SEND_FAILED,
    "success": False,
    "data": None,
    "msg": "Verification code sending failed. Please try again later. (1001)",
    "extension": {"exName": "BusinessRuntimeException", "exSrcApp": "bff-aia-support"},
}


def _route(*, send=None):
    def answer(url):
        body = PUZZLE
        if "send-verify-code" in url:
            body = send if send is not None else {
                "code": "0000",
                "success": True,
                "data": {"verifyCodeTicket": "sms-ticket"},
            }
        elif "captcha/v1/check/sec" in url:
            body = CHECK
        elif "get_vehicle_status" in url:
            body = STATUS
        return _FakeResp(body=json.dumps(body).encode())
    return answer


def _limiter():
    return Limiter(min_gap=0.0)


def _signed_in(http, **kw):
    client = GacClient("AU", http, limiter=_limiter(), **kw)
    now = int(time.time() * 1000)
    client._session.token, client._session.expire_time = "t", now + 3_600_000
    client._session.refresh_token, client._session.rexpire_time = "r", now + 3_600_000
    return client


def _versions(http):
    return [kw["headers"]["fnc-fnc-os-version-type"] for kw in http.kwargs]


def test_default_version_reaches_both_gateways():
    http = _FakeHttp(route=_route())
    client = _signed_in(http)

    async def go():
        await client.start_captcha()
        await client.get_status("V123")

    asyncio.run(go())
    assert _versions(http) == [APP_VERSION, APP_VERSION]


def test_explicit_app_version_reaches_both_gateways():
    http = _FakeHttp(route=_route())
    client = _signed_in(http, app_version=" 9.9.9 ")

    async def go():
        await client.start_captcha()
        await client.get_status("V123")

    asyncio.run(go())
    assert client.app_version == "9.9.9"
    assert _versions(http) == ["9.9.9", "9.9.9"]


@pytest.mark.parametrize("bad", ["", "   ", "2.0.35\r\nX-Injected: 1", "2.0.35 bad", 2035, True])
def test_invalid_app_version_is_rejected(bad):
    with pytest.raises(ValueError, match="invalid app_version"):
        GacClient("AU", Mock(), limiter=_limiter(), app_version=bad)


def test_advertised_version_is_outside_signed_fields():
    client = GacClient("AU", Mock(), limiter=_limiter())
    body = {"mobile": "412345678", "countryTelCode": "+61"}

    main_base = {
        "fnc-app-id": "app-android",
        "fnc-requestId": "12345678",
        "fnc-timestamp": "1794960000000",
        "fnc-fnc-os-version-type": APP_VERSION,
    }
    assert "fnc-fnc-os-version-type" not in MAIN_FIELDS
    assert sign(main_base, body, fields=MAIN_FIELDS, hmac_key=client._m.main_hmac) == sign(
        {**main_base, "fnc-fnc-os-version-type": "9.9.9"},
        body,
        fields=MAIN_FIELDS,
        hmac_key=client._m.main_hmac,
    )

    iov_base = {
        "fnc-app-id": "2",
        "fnc-request-id": "12345678",
        "fnc-timestamp": "1794960000000",
        "fnc-version": "v1",
        "fnc-fnc-os-version-type": APP_VERSION,
    }
    assert "fnc-fnc-os-version-type" not in IOV_FIELDS
    assert sign(iov_base, body, fields=IOV_FIELDS, hmac_key=client._m.iov_hmac) == sign(
        {**iov_base, "fnc-fnc-os-version-type": "9.9.9"},
        body,
        fields=IOV_FIELDS,
        hmac_key=client._m.iov_hmac,
    )


def test_refused_sms_send_raises_login_error_and_logs_code(caplog):
    http = _FakeHttp(route=_route(send=SEND_REFUSED))
    client = GacClient("AU", http, limiter=_limiter())

    async def run():
        await client.start_captcha()
        with pytest.raises(LoginError) as caught:
            await client.request_sms("0412345678", 100)
        assert "could not send SMS code" in str(caught.value)
        assert not isinstance(caught.value, CaptchaError)

    with caplog.at_level(logging.DEBUG, logger="gac_connect.client"):
        asyncio.run(run())

    assert sum("captcha/v1/get/sec" in u for u in http.paths) == 1
    assert sum("captcha/v1/check/sec" in u for u in http.paths) == 1
    assert sum("send-verify-code" in u for u in http.paths) == 1
    assert any(ERR_SMS_SEND_FAILED in rec.message for rec in caplog.records)


def test_cli_login_forwards_app_version(monkeypatch):
    pytest.importorskip("typer")
    from typer.testing import CliRunner

    from gac_connect import cli

    captured = {}

    def fake_client(http, region, timezone=None, app_version=None):
        captured["region"] = region
        captured["app_version"] = app_version
        mock_client = Mock()
        mock_client.start_captcha = AsyncMock(side_effect=LoginError("stop"))
        return mock_client

    monkeypatch.setattr(cli, "_client", fake_client)
    result = CliRunner().invoke(cli.app, ["login", "--mobile", "0412345678", "--region", "AU", "--app-version", "2.0.36"])
    assert result.exit_code != 0
    assert captured == {"region": "AU", "app_version": "2.0.36"}
