import concurrent.futures
import json
from unittest.mock import Mock

import pandas as pd
import pytest
import requests
from dhanhq import DhanContext, dhanhq

import auth
import config
import paper_live


def configure_login(monkeypatch):
    monkeypatch.setenv("DHAN_CLIENT_ID", "test-client")
    monkeypatch.setenv("DHAN_PIN", "123456")
    monkeypatch.setenv("DHAN_TOTP_CODE", "123456")


def test_single_flight_reuses_memory_and_persisted_token(monkeypatch):
    configure_login(monkeypatch)
    monkeypatch.setattr(auth.time, "monotonic", lambda: 0.0)
    fresh = auth.DhanCredentials("test-client", "fresh-token")

    def generate(*args):
        auth.save_credentials(fresh)
        return fresh

    producer = Mock(side_effect=generate)
    monkeypatch.setattr(auth, "_generate_fresh_token", producer)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda _: auth.recover_access_token("test-client", rejected_token="old-token"),
            range(4),
        ))
    assert all(value.access_token == "fresh-token" for value in results)
    producer.assert_called_once()
    assert auth.get_dhan_context().get_access_token() == "fresh-token"
    monkeypatch.setattr(auth, "_ACTIVE_CREDENTIALS", None)
    assert auth.recover_access_token("test-client").access_token == "fresh-token"
    producer.assert_called_once()


@pytest.mark.parametrize("first_fails", [False, True])
def test_generation_attempts_are_at_least_65_seconds_apart(monkeypatch, first_fails):
    configure_login(monkeypatch)
    clock = [0.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    producer = Mock(side_effect=[
        auth.TransientAuthError("unavailable") if first_fails else
        auth.DhanCredentials("test-client", "first-token"),
        auth.DhanCredentials("test-client", "second-token"),
    ])
    monkeypatch.setattr(auth, "_generate_fresh_token", producer)
    if first_fails:
        with pytest.raises(auth.TransientAuthError):
            auth.recover_access_token("test-client")
    else:
        auth.recover_access_token("test-client")
    clock[0] = 64.999
    with pytest.raises(auth.AutoLoginCooldownError):
        auth.recover_access_token("test-client", rejected_token="first-token")
    assert producer.call_count == 1
    clock[0] = 65.0
    assert auth.recover_access_token("test-client").access_token == "second-token"
    assert producer.call_count == 2
    with pytest.raises(auth.AutoLoginCooldownError):
        auth.renew_active_token(auth.DhanCredentials("test-client", "second-token"))


def response(status=200, code="DH-906"):
    value = requests.Response()
    value.status_code = status
    value._content = json.dumps(
        {} if status == 200 else {"errorCode": code, "errorMessage": "Invalid Token"}
    ).encode()
    return value


def client_with_transport(token):
    client = dhanhq(DhanContext("test-client", token))
    client.dhan_http = paper_live.PaperMarketDataHTTP("test-client", token)
    client.place_order = Mock()
    return client


def test_market_calls_reuse_token_and_send_v2_headers_and_json(tmp_path, monkeypatch):
    client = client_with_transport("cached-token")
    send = Mock(return_value=response())
    monkeypatch.setattr(client.dhan_http.session, "post", send)
    login = Mock(side_effect=AssertionError("Healthy requests must not log in"))
    monkeypatch.setattr(auth, "_generate_fresh_token", login)
    bot = paper_live.PaperLive(client, pd.DataFrame(), "2", tmp_path / "report.json")
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    for name, endpoint in (("ticker_data", "ltp"), ("ohlc_data", "ohlc"), ("quote_data", "quote")):
        assert bot.request_data("quote", getattr(client, name), {"NSE_FNO": [123]}) == {}
        args, kwargs = send.call_args
        assert args[0].endswith("/v2/marketfeed/" + endpoint)
        headers = requests.structures.CaseInsensitiveDict(kwargs["headers"])
        assert headers["access-token"] == "cached-token"
        assert headers["client-id"] == "test-client"
        assert headers["Content-Type"] == "application/json"
        assert json.loads(kwargs["data"]) == {"NSE_FNO": [123], "dhanClientId": "test-client"}
    login.assert_not_called()
    client.place_order.assert_not_called()


@pytest.mark.parametrize("code", ["DH-906", "DH-901"])
def test_rejected_token_pauses_http_until_controlled_recovery(
    tmp_path, monkeypatch, capsys, code
):
    configure_login(monkeypatch)
    clock = [0.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    client = client_with_transport("old-token")
    old_send = Mock(return_value=response(400, code))
    monkeypatch.setattr(client.dhan_http.session, "post", old_send)
    fresh = auth.DhanCredentials("test-client", "new-token")
    producer = Mock(side_effect=[auth.TransientAuthError("unavailable"), fresh])
    monkeypatch.setattr(auth, "_generate_fresh_token", producer)
    new_http = paper_live.PaperMarketDataHTTP("test-client", "new-token")
    new_send = Mock(return_value=response())
    monkeypatch.setattr(new_http.session, "post", new_send)
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", Mock(return_value=new_http))
    bot = paper_live.PaperLive(client, pd.DataFrame(), "2", tmp_path / "report.json")
    for instant in (0.0, 1.0, 30.0, 64.999):
        clock[0] = instant
        with pytest.raises(paper_live.DhanDataAuthError, match="65s"):
            bot.request_data("quote", client.quote_data, {"NSE_FNO": [123]})
    old_send.assert_called_once()
    assert producer.call_count == 1
    assert capsys.readouterr().out.count(auth.AUTO_LOGIN_PAUSE_MESSAGE) == 1
    clock[0] = 65.0
    assert bot.request_data("quote", client.quote_data, {"NSE_FNO": [123]}) == {}
    assert producer.call_count == 2
    new_send.assert_called_once()
    client.place_order.assert_not_called()


def test_env_update_resumes_without_login_credentials(tmp_path, monkeypatch):
    client = client_with_transport("rejected-token")
    monkeypatch.setattr(client.dhan_http.session, "post", Mock(return_value=response(400)))
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    bot = paper_live.PaperLive(client, pd.DataFrame(), "2", tmp_path / "report.json")
    with pytest.raises(paper_live.DhanDataAuthError):
        bot.request_data("quote", client.quote_data, {"NSE_FNO": [123]})
    auth.TOKEN_FILE.with_name(".env").write_text("DHAN_ACCESS_TOKEN=updated-token\n")
    new_http = paper_live.PaperMarketDataHTTP("test-client", "updated-token")
    monkeypatch.setattr(new_http.session, "post", Mock(return_value=response()))
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", Mock(return_value=new_http))
    assert bot.request_data("quote", client.quote_data, {"NSE_FNO": [123]}) == {}
    assert client.dhan_http.access_token == "updated-token"


def test_context_does_not_fall_back_to_rejected_config_token(monkeypatch):
    monkeypatch.setenv("DHAN_CLIENT_ID", "test-client")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "rejected-token")
    monkeypatch.setattr(config, "CLIENT_ID", "test-client")
    monkeypatch.setattr(config, "ACCESS_TOKEN", "rejected-token")
    auth.reject_access_token("rejected-token")
    with pytest.raises(ValueError):
        config.get_dhan_context()


def test_rejected_unexpired_token_is_not_renewed_or_ensured(monkeypatch):
    configure_login(monkeypatch)
    rejected = auth.DhanCredentials("test-client", "rejected-token", expiry="2999-01-01")
    auth.save_credentials(rejected)
    auth.reject_access_token(rejected.access_token)
    http = Mock(side_effect=AssertionError("Rejected tokens must not be sent"))
    monkeypatch.setattr(auth, "_http_json", http)
    with pytest.raises(auth.ExpiredTokenError):
        auth.renew_active_token(rejected)
    with pytest.raises(auth.ExpiredTokenError):
        auth.ensure_access_token()

    fresh = auth.DhanCredentials("test-client", "fresh-token", expiry="2999-01-01")

    def generate(*args):
        auth.save_credentials(fresh)
        return fresh

    producer = Mock(side_effect=generate)
    monkeypatch.setattr(auth, "_generate_fresh_token", producer)
    assert auth.ensure_access_token(allow_fresh_totp=True) == fresh
    assert auth.ensure_access_token() == fresh
    producer.assert_called_once()
    http.assert_not_called()
