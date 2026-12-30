import tempfile

import pytest
from requests import ConnectionError as RequestsConnectionError, Response
from requests_toolbelt.multipart.encoder import MultipartEncoderMonitor
from copr.test import mock
from copr.v3.exceptions import CoprRequestException, CoprTimeoutException
from copr.v3.requests import FileRequest, Request, munchify


def _response(status_code, content=b"{}"):
    response = Response()
    response.status_code = status_code
    response.reason = "Gateway Timeout" if status_code == 504 else ""
    response.request = mock.Mock(method="POST")
    # pylint: disable-next=protected-access
    response._content = content
    return response


class TestResponse(object):
    def test_munchify(self):
        response = mock.Mock(spec=Response)
        response.json.return_value = {"id": 1, "foo": "bar"}
        response.headers = {"Status": "200 OK"}

        entity = munchify(response)
        assert entity.id == 1
        assert entity.foo == "bar"
        assert entity.__response__ == response
        assert entity.__response__.headers["Status"] == "200 OK"
        assert entity.__response__.json()["foo"] == "bar"


class TestRequest(object):
    def test_endpoint_url(self):
        r1 = Request(api_base_url="http://copr/api_3")
        assert r1.endpoint_url("foo") == "http://copr/api_3/foo"

        # Leading and/or trailing slash should not be a problem
        r2 = Request(api_base_url="http://copr/api_3/")
        assert r2.endpoint_url("/foo/bar") == "http://copr/api_3/foo/bar"

    @mock.patch('requests.Session.request')
    def test_send(self, request):
        req1 = Request(api_base_url="http://copr/api_3")
        resp1 = req1.send(endpoint="foo")

        request.assert_called_once()
        args, kwargs = request.call_args
        assert kwargs["method"] == "GET"
        assert kwargs["url"] == "http://copr/api_3/foo"


@mock.patch("copr.v3.requests.time.sleep")
@mock.patch("requests.request")
class TestRepeatedRequest(object):
    @pytest.mark.parametrize("method", ["GET", "POST"])
    @pytest.mark.parametrize("status_code", [408, 500, 502, 503, 504])
    def test_temporary_error(self, request, sleep, status_code, method):
        request.side_effect = [_response(status_code), _response(status_code), _response(200)]
        req = Request(api_base_url="http://copr/api_3", connection_attempts=3)
        assert req.send(endpoint="foo", method=method).status_code == 200
        assert request.call_count == 3
        assert [call[0][0] for call in sleep.call_args_list] == [5, 10]

    def test_last_error_is_raised(self, request, sleep):
        request.side_effect = [_response(504, b"<html>")] * 3
        req = Request(api_base_url="http://copr/api_3", connection_attempts=3)
        with pytest.raises(CoprTimeoutException) as exc:
            req.send(endpoint="foo", method="POST")
        assert "Gateway Timeout" in str(exc.value)
        assert request.call_count == 3
        assert sleep.call_count == 2

    def test_connection_error(self, request, sleep):
        request.side_effect = RequestsConnectionError()
        req = Request(api_base_url="http://copr/api_3", connection_attempts=3)
        with pytest.raises(CoprRequestException) as exc:
            req.send(endpoint="foo")
        assert "Unable to connect" in str(exc.value)
        assert request.call_count == 3
        assert sleep.call_count == 2

    @pytest.mark.parametrize("attempts, status_code", [(1, 504), (3, 400), (3, 404)])
    def test_not_repeated(self, request, sleep, attempts, status_code):
        request.side_effect = [_response(status_code, b'{"error": "foo"}')]
        req = Request(api_base_url="http://copr/api_3", connection_attempts=attempts)
        with pytest.raises(Exception, match="foo"):
            req.send(endpoint="foo")
        assert request.call_count == 1
        assert sleep.call_count == 0

    @pytest.mark.parametrize("failure", [401, 504, RequestsConnectionError()])
    def test_file_is_sent_again(self, request, _sleep, failure):
        bodies = []

        def _request(**kwargs):
            body = kwargs["data"].read()
            assert kwargs["headers"]["Content-Type"] == kwargs["data"].content_type
            bodies.append(body)
            if len(bodies) > 1:
                return _response(200)
            if isinstance(failure, Exception):
                raise failure
            return _response(failure)

        request.side_effect = _request
        # Not BytesIO: the encoder copies it, so it would not need a rewind
        with tempfile.TemporaryFile() as rpm:
            rpm.write(b"rpm content")
            rpm.seek(0)
            req = FileRequest(
                api_base_url="http://copr/api_3",
                files={"pkgs": ("f.rpm", rpm, "application/x-rpm")},
                connection_attempts=3,
            )
            req.send(endpoint="foo", method="POST", data={"a": 1})
        assert len(bodies) == 2
        for body in bodies:
            assert b"rpm content" in body
            assert b'{"a": 1}' in body


class TestFileRequest(object):
    def test_request_params_dict_files(self):
        req = FileRequest(
            api_base_url="http://copr/api_3",
            files={"pkgs": ("f.rpm", b"data", "application/x-rpm")},
        )
        # pylint: disable-next=protected-access
        params = req._request_params(endpoint="foo", method="POST", data={"a": 1})

        assert isinstance(params["data"], MultipartEncoderMonitor)
        assert params["json"] is None
        fields = params["data"].encoder.fields
        assert fields["pkgs"] == ("f.rpm", b"data", "application/x-rpm")
        assert fields["json"][0] == "json"
