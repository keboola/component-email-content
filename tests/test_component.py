import imaplib
import json
import os
import ssl
import tempfile
import unittest
from unittest import mock
from unittest.mock import MagicMock, PropertyMock, patch

from freezegun import freeze_time
from imap_tools import (  # type: ignore[attr-defined]
    MailboxFetchError,
    MailboxFolderStatusValueError,
    MailboxLogoutError,
    MailboxUidsError,
    UnexpectedCommandStatusError,
)
from keboola.component.exceptions import UserException

from component import (
    RESULT_COLUMNS,
    Component,
)
from configuration import CONNECTION_METHOD_GRAPH, CONNECTION_METHOD_IMAP, Configuration
from graph_client import GraphEmailFetcher
from imap_client import ImapEmailFetcher


class TestComponent(unittest.TestCase):
    # set global time to 2010-10-10 - affects functions like datetime.now()
    @freeze_time("2010-10-10")
    # set KBC_DATADIR env to non-existing dir
    @mock.patch.dict(os.environ, {"KBC_DATADIR": "./non-existing-dir"})
    def test_run_no_cfg_fails(self):
        with self.assertRaises(ValueError):
            comp = Component()
            comp.run()


# Sample Graph API responses for mocking
SAMPLE_GRAPH_MESSAGE = {
    "id": "AAMkAGU_test_message_id",
    "subject": "Test Subject",
    "from": {"emailAddress": {"name": "Sender Name", "address": "sender@example.com"}},
    "toRecipients": [
        {
            "emailAddress": {
                "name": "Recipient One",
                "address": "recipient1@example.com",
            }
        },
        {
            "emailAddress": {
                "name": "Recipient Two",
                "address": "recipient2@example.com",
            }
        },
    ],
    "receivedDateTime": "2024-01-15T10:30:00Z",
    "hasAttachments": True,
    "isRead": False,
    "body": {"contentType": "html", "content": "<p>Hello World</p>"},
    "internetMessageHeaders": [
        {"name": "From", "value": "sender@example.com"},
        {"name": "To", "value": "recipient1@example.com"},
        {"name": "Subject", "value": "Test Subject"},
    ],
    "_body_text": "Hello World",
}

SAMPLE_GRAPH_ATTACHMENT = {
    "id": "att_123",
    "name": "report.csv",
    "contentType": "text/csv",
    "size": 1024,
    "isInline": False,
    "contentBytes": "Y29sX2EsY29sX2IKMSwyIAo=",
}

SAMPLE_GRAPH_INLINE_ATTACHMENT = {
    "id": "att_inline_456",
    "name": "image.png",
    "contentType": "image/png",
    "size": 512,
    "isInline": True,
}


class _GraphTestBase(unittest.TestCase):
    """Base class that sets up a GraphEmailFetcher with mocked configuration for Graph API tests."""

    def setUp(self):
        # Create a mock component
        self.mock_component = MagicMock()
        self.mock_component.environment_variables = MagicMock()
        self.mock_component.environment_variables.component_id = "kds-team.ex-ms-outlook-email-content"

    def _create_config(self, overrides=None):
        """Create a Configuration object with default Graph API test params."""
        params = {
            "user_name": "test@example.com",
            "connection_method": CONNECTION_METHOD_GRAPH,
            "download_content": True,
            "download_attachments": False,
            "mark_seen": True,
            "date_since": "",
            "imap_folder": "inbox",
            "graph_filter": "",
            "attachment_pattern": "",
        }
        if overrides:
            params.update(overrides)
        return Configuration(**params)

    def _create_fetcher(self, config_overrides=None):
        """Create a GraphEmailFetcher with a Configuration object."""
        config = self._create_config(config_overrides)
        fetcher = GraphEmailFetcher.__new__(GraphEmailFetcher)
        fetcher.component = self.mock_component
        fetcher.config = config
        fetcher._graph_session = None
        return fetcher


class TestGraphApiRowBuilder(_GraphTestBase):
    """Test that Graph API produces rows with the same columns as IMAP."""

    def test_build_email_row_has_correct_columns(self):
        fetcher = self._create_fetcher()
        row = fetcher._build_email_row(SAMPLE_GRAPH_MESSAGE, [SAMPLE_GRAPH_ATTACHMENT])

        for col in RESULT_COLUMNS:
            self.assertIn(col, row, f"Missing column: {col}")
        self.assertEqual(set(row.keys()), set(RESULT_COLUMNS))

    def test_build_email_row_values(self):
        fetcher = self._create_fetcher()
        row = fetcher._build_email_row(SAMPLE_GRAPH_MESSAGE, [SAMPLE_GRAPH_ATTACHMENT])

        self.assertEqual(row["uid"], "AAMkAGU_test_message_id")
        self.assertEqual(row["mail_box"], "test@example.com")
        self.assertEqual(row["date"], "2024-01-15T10:30:00Z")
        self.assertEqual(row["from"], "sender@example.com")
        self.assertEqual(row["to"], "recipient1@example.com;recipient2@example.com")
        self.assertEqual(row["subject"], "Test Subject")
        self.assertEqual(row["body"], "Hello World")
        self.assertIn("<p>Hello World</p>", row["body_html"])
        self.assertEqual(row["number_of_attachments"], 1)
        self.assertEqual(row["attachment_names"], ["report.csv"])
        self.assertIsInstance(row["pk"], str)
        self.assertEqual(len(row["pk"]), 32)  # MD5 hex digest

    def test_build_email_row_inline_attachments_excluded(self):
        fetcher = self._create_fetcher()
        row = fetcher._build_email_row(
            SAMPLE_GRAPH_MESSAGE,
            [SAMPLE_GRAPH_ATTACHMENT, SAMPLE_GRAPH_INLINE_ATTACHMENT],
        )
        self.assertEqual(row["number_of_attachments"], 1)
        self.assertEqual(row["attachment_names"], ["report.csv"])

    def test_build_email_row_empty_message(self):
        fetcher = self._create_fetcher()
        empty_msg = {
            "id": "empty_msg_id",
            "subject": "",
            "from": {},
            "toRecipients": [],
            "receivedDateTime": "2024-01-01T00:00:00Z",
            "hasAttachments": False,
            "isRead": True,
            "body": {"contentType": "html", "content": ""},
            "internetMessageHeaders": [],
            "_body_text": "",
        }
        row = fetcher._build_email_row(empty_msg, [])

        self.assertEqual(row["from"], "")
        self.assertEqual(row["to"], "")
        self.assertEqual(row["subject"], "")
        self.assertEqual(row["body"], "")
        self.assertEqual(row["number_of_attachments"], 0)
        self.assertEqual(row["attachment_names"], [])

    def test_build_email_row_headers_json(self):
        fetcher = self._create_fetcher()
        row = fetcher._build_email_row(SAMPLE_GRAPH_MESSAGE, [])

        headers = json.loads(row["headers"])
        self.assertEqual(headers["From"], "sender@example.com")
        self.assertEqual(headers["Subject"], "Test Subject")


class TestGraphApiPkBuilder(_GraphTestBase):
    """Test primary key generation for Graph API messages."""

    def test_pk_is_deterministic(self):
        fetcher = self._create_fetcher()
        from_addr, to_addrs, _, _, size = fetcher._extract_message_fields(SAMPLE_GRAPH_MESSAGE)
        pk1 = fetcher._build_email_pk(SAMPLE_GRAPH_MESSAGE, from_addr, to_addrs, size)
        pk2 = fetcher._build_email_pk(SAMPLE_GRAPH_MESSAGE, from_addr, to_addrs, size)
        self.assertEqual(pk1, pk2)

    def test_pk_is_md5_hex(self):
        fetcher = self._create_fetcher()
        from_addr, to_addrs, _, _, size = fetcher._extract_message_fields(SAMPLE_GRAPH_MESSAGE)
        pk = fetcher._build_email_pk(SAMPLE_GRAPH_MESSAGE, from_addr, to_addrs, size)
        self.assertEqual(len(pk), 32)
        int(pk, 16)

    def test_different_messages_have_different_pks(self):
        fetcher = self._create_fetcher()
        msg2 = dict(SAMPLE_GRAPH_MESSAGE)
        msg2["id"] = "different_id"

        from_addr1, to_addrs1, _, _, size1 = fetcher._extract_message_fields(SAMPLE_GRAPH_MESSAGE)
        from_addr2, to_addrs2, _, _, size2 = fetcher._extract_message_fields(msg2)
        pk1 = fetcher._build_email_pk(SAMPLE_GRAPH_MESSAGE, from_addr1, to_addrs1, size1)
        pk2 = fetcher._build_email_pk(msg2, from_addr2, to_addrs2, size2)
        self.assertNotEqual(pk1, pk2)


class TestGraphApiQueryParams(_GraphTestBase):
    """Test Graph API query parameter building."""

    def test_build_params_no_filter(self):
        fetcher = self._create_fetcher({"graph_filter": "", "date_since": ""})
        params = fetcher._build_query_params()

        self.assertEqual(params["$top"], "100")
        self.assertIn("$orderby", params)
        self.assertNotIn("$filter", params)

    def test_build_params_with_graph_filter(self):
        fetcher = self._create_fetcher(
            {
                "graph_filter": "from/emailAddress/address eq 'test@example.com'",
                "date_since": "",
            }
        )
        params = fetcher._build_query_params()

        self.assertIn("$filter", params)
        self.assertIn("from/emailAddress/address eq 'test@example.com'", params["$filter"])

    @freeze_time("2024-06-15")
    def test_build_params_with_date_since(self):
        fetcher = self._create_fetcher({"graph_filter": "", "date_since": "2024-01-01"})
        params = fetcher._build_query_params()

        self.assertIn("$filter", params)
        self.assertIn("receivedDateTime ge", params["$filter"])

    @freeze_time("2024-06-15")
    def test_build_params_with_both_filters(self):
        fetcher = self._create_fetcher(
            {
                "graph_filter": "hasAttachments eq true",
                "date_since": "2024-01-01",
            }
        )
        params = fetcher._build_query_params()

        self.assertIn("$filter", params)
        self.assertIn("hasAttachments eq true", params["$filter"])
        self.assertIn("receivedDateTime ge", params["$filter"])
        self.assertIn(" and ", params["$filter"])


class TestGraphApiFolderResolve(_GraphTestBase):
    """Test Graph API folder name resolution."""

    def test_well_known_folder_inbox(self):
        fetcher = self._create_fetcher()
        fetcher._graph_session = MagicMock()
        self.assertEqual(fetcher._resolve_graph_folder("INBOX"), "inbox")

    def test_well_known_folder_sent_items(self):
        fetcher = self._create_fetcher()
        fetcher._graph_session = MagicMock()
        self.assertEqual(fetcher._resolve_graph_folder("Sent Items"), "sentitems")

    def test_well_known_folder_drafts(self):
        fetcher = self._create_fetcher()
        fetcher._graph_session = MagicMock()
        self.assertEqual(fetcher._resolve_graph_folder("drafts"), "drafts")

    def test_well_known_folder_case_insensitive(self):
        fetcher = self._create_fetcher()
        fetcher._graph_session = MagicMock()
        self.assertEqual(fetcher._resolve_graph_folder("DRAFTS"), "drafts")
        self.assertEqual(fetcher._resolve_graph_folder("Inbox"), "inbox")


class TestConnectionMethodProperty(unittest.TestCase):
    """Test connection method detection properties."""

    def setUp(self):
        self.comp = Component.__new__(Component)

    def _patch_config(self, params=None):
        """Patch the configuration property and environment_variables on the component."""
        default_params = {
            "user_name": "test@example.com",
            "connection_method": params.get("connection_method", CONNECTION_METHOD_GRAPH)
            if params
            else CONNECTION_METHOD_GRAPH,
        }
        if params:
            default_params.update(params)

        cfg = MagicMock()
        cfg.parameters = default_params
        cfg.image_parameters = {}

        config_patcher = patch.object(
            type(self.comp),
            "configuration",
            new_callable=PropertyMock,
            return_value=cfg,
        )
        self.mock_config = config_patcher.start()
        self.addCleanup(config_patcher.stop)

        self.comp.environment_variables = MagicMock()
        self.comp.environment_variables.component_id = "kds-team.ex-ms-outlook-email-content"
        return cfg

    def test_use_graph_api_true(self):
        self._patch_config(params={"connection_method": CONNECTION_METHOD_GRAPH})
        self.assertTrue(self.comp._use_graph_api)

    def test_use_graph_api_false_imap(self):
        self._patch_config(params={"connection_method": CONNECTION_METHOD_IMAP})
        self.assertFalse(self.comp._use_graph_api)

    def test_use_graph_api_false_generic_component(self):
        self._patch_config(params={"connection_method": CONNECTION_METHOD_GRAPH})
        self.comp.environment_variables.component_id = "kds-team.ex-email-content"
        self.assertFalse(self.comp._use_graph_api)

    def test_default_connection_method_is_imap(self):
        self._patch_config(params={})
        # Remove connection_method to test default
        self.comp.configuration.parameters = {"user_name": "test@example.com"}
        self.assertEqual(self.comp.connection_method, CONNECTION_METHOD_IMAP)


class TestValidation(unittest.TestCase):
    """Test configuration validation."""

    def test_graph_api_does_not_require_host(self):
        """Graph API connection should work without host parameter."""
        config = Configuration(
            connection_method=CONNECTION_METHOD_GRAPH,
            user_name="test@example.com",
            download_content=True,
        )
        # Should not raise - host is not required for Graph API
        self.assertEqual(config.connection_method, CONNECTION_METHOD_GRAPH)
        self.assertEqual(config.host, "")  # Default empty string is OK

    def test_imap_requires_host(self):
        """IMAP connection requires host parameter."""
        with self.assertRaises(UserException) as cm:
            Configuration(
                connection_method=CONNECTION_METHOD_IMAP,
                user_name="test@example.com",
                download_content=True,
                # Missing host - should fail validation
            )
        self.assertIn("host is required", str(cm.exception))

    def test_requires_download_option(self):
        """Must enable at least one of download_content or download_attachments."""
        with self.assertRaises(UserException) as cm:
            Configuration(
                user_name="test@example.com",
                host="outlook.office365.com",
                download_content=False,
                download_attachments=False,
            )
        self.assertIn("Nothing selected for download", str(cm.exception))


class _ImapFetchTestBase(unittest.TestCase):
    """Fixtures for driving ``ImapEmailFetcher.fetch()`` with a lazily-failing message generator."""

    @staticmethod
    def _messages(exc=None):
        """A lazy message generator that either yields nothing or raises on first iteration."""

        def generator():
            if exc is not None:
                raise exc
            return
            yield  # pragma: no cover - unreachable, makes this a generator

        return generator()

    def _fetcher(self, exc=None):
        config = MagicMock()
        config.query = "ALL"
        config.date_since = None
        config.host = "imap.example.com"
        config.user_name = "user@example.com"
        config.attachment_pattern = None

        # The client is injected below, so the real connection setup must not run.
        patcher = patch.object(ImapEmailFetcher, "_init_imap_client", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

        fetcher = ImapEmailFetcher(MagicMock(), config)
        client = MagicMock()
        client.folder.get.return_value = "INBOX"
        client.fetch.return_value = self._messages(exc)
        fetcher._imap_client = client
        return fetcher

    def _output_table(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".csv", delete=False)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        table = MagicMock()
        table.full_path = tmp.name
        return table

    def _fetch(self, fetcher):
        return fetcher.fetch(
            self._output_table(),
            download_content=True,
            download_attachments=False,
            mark_seen=False,
        )


class TestImapConnectionLostDuringFetch(_ImapFetchTestBase):
    """A TLS/socket drop while reading messages surfaces as a UserException, not an internal error.

    ``imap_tools`` issues the IMAP SEARCH/FETCH lazily, as the generator returned by
    ``fetch()`` is iterated, so a connection dropped mid-read raises ``ssl.SSLEOFError``
    inside the write loop. That is not an ``imaplib.IMAP4.error``, so it escaped both
    existing handlers in ``ImapEmailFetcher.fetch()`` and the job died with an opaque
    internal error (exit 2) instead of a clear user error (exit 1).
    """

    def test_ssl_eof_raises_user_exception(self):
        # The exact failure observed in production.
        exc = ssl.SSLEOFError("EOF occurred in violation of protocol (_ssl.c:2501)")
        with self.assertRaises(UserException) as cm:
            self._fetch(self._fetcher(exc))
        message = str(cm.exception)
        self.assertIn("connection to the IMAP server", message)
        self.assertIn("was lost while reading messages", message)

    def test_connection_reset_raises_user_exception(self):
        with self.assertRaises(UserException):
            self._fetch(self._fetcher(ConnectionResetError("Connection reset by peer")))

    def test_local_os_error_is_not_reclassified(self):
        # Guards the narrowness: a local disk failure is a plain OSError and must still
        # surface as an internal error, not be mislabelled as a mail server problem.
        with self.assertRaises(OSError) as cm:
            self._fetch(self._fetcher(OSError(28, "No space left on device")))
        self.assertNotIsInstance(cm.exception, UserException)

    def test_successful_fetch_is_unaffected(self):
        # Happy path: no exception, the output table is still returned as before.
        fetcher = self._fetcher()
        results = self._fetch(fetcher)
        self.assertEqual(len(results), 1)


class TestImapServerRejectsCommandDuringFetch(_ImapFetchTestBase):
    """A "NO"/"BAD" IMAP reply while reading messages surfaces as a UserException.

    ``imap_tools`` issues the IMAP UID SEARCH/FETCH lazily, as the generator returned by
    ``fetch()`` is iterated, so a command the server rejects mid-read raises one of the
    ``UnexpectedCommandStatusError`` subclasses (``MailboxFetchError``, ``MailboxUidsError``,
    ...) inside the write loop. Those live in ``imap_tools``' own hierarchy
    (``ImapToolsError`` -> ``Exception``); they are neither an ``imaplib.IMAP4.error`` nor a
    socket error, so they escaped every handler in ``ImapEmailFetcher.fetch()`` and the job
    died with an opaque internal error (exit 2) instead of a clear user error (exit 1).
    """

    def test_fetch_rejected_by_server_raises_user_exception(self):
        # The exact failure observed in production: the server answered a mid-read UID FETCH
        # with NO. str(exc) reproduces the log line byte-for-byte.
        exc = MailboxFetchError(command_result=("NO", [b"System Error (Failure)"]), expected="OK")
        self.assertEqual(
            str(exc),
            'Response status "OK" expected, but "NO" received. Data: [b\'System Error (Failure)\']',
        )

        with self.assertRaises(UserException) as cm:
            self._fetch(self._fetcher(exc))
        message = str(cm.exception)
        self.assertIn("rejected a command while reading messages", message)
        # The server's own reply must reach the user, it is the only actionable detail.
        self.assertIn("System Error (Failure)", message)

    def test_uid_search_rejected_by_server_raises_user_exception(self):
        # The UID SEARCH is issued by the same lazy generator, so it fails at the same place.
        exc = MailboxUidsError(command_result=("BAD", [b"Could not parse command"]), expected="OK")
        with self.assertRaises(UserException) as cm:
            self._fetch(self._fetcher(exc))
        self.assertIn("Could not parse command", str(cm.exception))

    def test_unrelated_imap_tools_error_is_not_reclassified(self):
        # Guards the narrowness: the handler is scoped to UnexpectedCommandStatusError, not to
        # the whole ImapToolsError hierarchy, so a non-command error still surfaces as before.
        with self.assertRaises(MailboxFolderStatusValueError) as cm:
            self._fetch(self._fetcher(MailboxFolderStatusValueError("bad status value")))
        self.assertNotIsInstance(cm.exception, UserException)

    def test_local_os_error_is_still_not_reclassified(self):
        # imap_tools errors do not derive from OSError, so adding the handler above must not
        # start swallowing local disk failures.
        self.assertFalse(issubclass(UnexpectedCommandStatusError, OSError))
        with self.assertRaises(OSError) as cm:
            self._fetch(self._fetcher(OSError(28, "No space left on device")))
        self.assertNotIsInstance(cm.exception, UserException)


class TestImapLogoutFailure(_ImapFetchTestBase):
    """A failed IMAP LOGOUT surfaces as a UserException, not an opaque internal error.

    ``ImapEmailFetcher.close()`` issues an IMAP LOGOUT, a full round-trip to the mail
    server that happens *after* every message has been read and written. If the server or
    the network has dropped the session by then, imaplib wraps the socket error as
    ``imaplib.IMAP4.abort`` ("socket error: EOF occurred in violation of protocol"). That
    is raised outside ``fetch()``, so none of the handlers there matched it and the job
    died with an opaque internal error (exit 2) - the same transient mail server problem
    that a drop mid-read already reports as a clear user error (exit 1).
    """

    def _closing_fetcher(self, exc=None):
        """A fetcher whose injected client fails (or not) on ``logout()``."""
        fetcher = self._fetcher()
        if exc is not None:
            fetcher._imap_client.logout.side_effect = exc
        return fetcher

    def test_socket_error_on_logout_raises_user_exception(self):
        # The exact failure observed in production: imaplib wraps the dropped TLS socket
        # as IMAP4.abort, and str(exc) reproduces the log line byte-for-byte.
        exc = imaplib.IMAP4.abort("socket error: EOF occurred in violation of protocol (_ssl.c:2503)")
        self.assertIsInstance(exc, imaplib.IMAP4.error)

        with self.assertRaises(UserException) as cm:
            self._closing_fetcher(exc).close()
        message = str(cm.exception)
        self.assertIn("connection to the IMAP server", message)
        self.assertIn("was lost while closing", message)
        # The server's own wording must reach the user, it is the only actionable detail.
        self.assertIn("EOF occurred in violation of protocol", message)

    def test_ssl_error_on_logout_raises_user_exception(self):
        # Not every drop is wrapped by imaplib - a raw TLS error can reach close() too.
        with self.assertRaises(UserException):
            self._closing_fetcher(ssl.SSLEOFError("EOF occurred in violation of protocol")).close()

    def test_connection_reset_on_logout_raises_user_exception(self):
        with self.assertRaises(UserException):
            self._closing_fetcher(ConnectionResetError("Connection reset by peer")).close()

    def test_server_rejects_logout_raises_user_exception(self):
        # imap_tools checks the LOGOUT reply for "BYE" and raises its own error otherwise.
        exc = MailboxLogoutError(command_result=("NO", [b"System Error (Failure)"]), expected="BYE")
        with self.assertRaises(UserException) as cm:
            self._closing_fetcher(exc).close()
        self.assertIn("System Error (Failure)", str(cm.exception))

    def test_local_os_error_on_logout_is_not_reclassified(self):
        # Guards the narrowness: only IMAP/TLS/socket failures are reclassified, so an
        # unrelated local error must still surface exactly as it did before.
        with self.assertRaises(OSError) as cm:
            self._closing_fetcher(OSError(28, "No space left on device")).close()
        self.assertNotIsInstance(cm.exception, UserException)

    def test_successful_logout_is_unaffected(self):
        # Happy path: logout is still called exactly once and close() still returns None.
        fetcher = self._closing_fetcher()
        self.assertIsNone(fetcher.close())
        fetcher._imap_client.logout.assert_called_once_with()

    def test_close_without_client_is_a_noop(self):
        fetcher = self._fetcher()
        fetcher._imap_client = None
        self.assertIsNone(fetcher.close())


if __name__ == "__main__":
    unittest.main()
