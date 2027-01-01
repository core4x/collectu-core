import logging

# Third-party imports.
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import requests

logging.getLogger("urllib3").setLevel(logging.ERROR)


def create_resilient_session() -> requests.Session:
    """
    Creates a resilient session with automatic retries on network errors
    and common HTTP 5xx / 429 status codes.
    """
    session = requests.Session()

    retry = Retry(
        total=1,
        connect=1,
        read=1,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=None,
        raise_on_status=False,
        respect_retry_after_header=True,
    )

    adapter = HTTPAdapter(
        max_retries=retry,
        pool_connections=100,
        pool_maxsize=100,
    )

    session.mount("http://", adapter)
    session.mount("https://", adapter)

    return session


def raise_for_status(response: requests.Response) -> None:
    """
    Raise for an error response as response.raise_for_status does - with what the server said about it.

    requests names the status and the url only, while the body holds the reason: the hub refuses the report of an app id
    registered to another account with a 409 that says what to do about it, and a public module without a license with a
    400. Only a detail that is a string is added, which is a message written for a person - the list of a validation
    error echoes the request, which may be a whole report.

    :param response: The response.
    :raises requests.HTTPError: If the response is an error.
    """
    try:
        response.raise_for_status()
    except requests.HTTPError as error:
        try:
            body = response.json()
        except ValueError:
            body = None
        detail = body.get("detail") if isinstance(body, dict) else None
        if not isinstance(detail, str) or not detail.strip():
            raise
        raise requests.HTTPError("{0} - {1}".format(error, detail.strip()), response=response) from error
