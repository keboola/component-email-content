import csv
import hashlib
import imaplib
import json
import logging
import re
import socket
import ssl
from typing import TYPE_CHECKING

from imap_tools import (  # type: ignore[attr-defined]
    MailBox,
    MailboxFolderSelectError,
    MailboxLoginError,
    MailMessage,
    UnexpectedCommandStatusError,
)
from keboola.component.dao import FileDefinition
from keboola.component.exceptions import UserException
from keboola.utils import header_normalizer
from keboola.utils.date import parse_datetime_interval
from keboola.utils.header_normalizer import NormalizerStrategy

if TYPE_CHECKING:
    from configuration import Configuration

# Microsoft OAuth scope for IMAP
MS_IMAP_SCOPE = ["https://outlook.office.com/IMAP.AccessAsUser.All"]


class ImapEmailFetcher:
    """Handles IMAP email fetching with OAuth or username/password authentication."""

    def __init__(self, component, config: "Configuration"):
        """
        Initialize IMAP email fetcher.

        Args:
            component: Component instance (for access to create_out_file_definition, OAuth methods, etc.)
            config: Configuration object with all parameters
        """
        self.component = component
        self.config = config
        self._imap_client = None

    def fetch(self, output_table, download_content, download_attachments, mark_seen):
        """
        Fetch emails via IMAP and write to output table.

        Args:
            output_table: Output table definition for emails
            download_content: Whether to download email content
            download_attachments: Whether to download attachments
            mark_seen: Whether to mark emails as read

        Returns:
            List of FileDefinition objects (output_table + attachments)
        """
        from component import RESULT_COLUMNS

        logging.info("Logging in via IMAP..")
        self._init_imap_client()

        query = self.config.query
        date_since_str = self.config.date_since or "2000-01-01"
        date_to = "now"
        since, to = parse_datetime_interval(date_since_str, date_to, strformat="%d-%b-%Y")
        since_search = f"(SINCE {since})"

        if self.config.date_since:
            query = f"{query} {since_search}"

        logging.info(f"Getting messages with query {query} from folder {self._imap_client.folder.get()}")
        msgs = self._imap_client.fetch(criteria=query, mark_seen=mark_seen)

        count = -1
        results = [output_table]
        try:
            with open(output_table.full_path, "w+", encoding="utf-8") as output:
                writer = csv.DictWriter(output, fieldnames=RESULT_COLUMNS, dialect="kbc")
                writer.writeheader()

                for count, msg in enumerate(msgs):
                    if download_content:
                        self._write_message_content(writer, msg)

                    if download_attachments:
                        results.extend(self._write_message_attachments(msg))

                    if count % 10 == 0:
                        logging.info(f"Processing messages {count + 1} - {count + 10}")
                        logging.info(f"Processed {len(results) - 1} attachments matching the pattern so far.")
        except imaplib.IMAP4.error as e:
            if "SEARCH command error" in str(e):
                raise UserException(f'Invalid search query, please check the syntax: "{query}"')
        except (ssl.SSLError, ConnectionError, TimeoutError) as e:
            # imap_tools issues the IMAP SEARCH/FETCH lazily, as the generator above is
            # iterated, so a TLS connection dropped mid-read surfaces here rather than at
            # login. These are socket-level errors (e.g. ssl.SSLEOFError "EOF occurred in
            # violation of protocol") and are NOT imaplib.IMAP4.error, so neither handler
            # here caught them and they propagated as an opaque internal error. Surface them
            # the way a connection failure at login already is - as a clear user error.
            # Deliberately narrow: a local disk failure while writing the CSV or an
            # attachment raises a plain OSError, which is not matched by any of these.
            raise UserException(
                f"The connection to the IMAP server '{self.config.host}' was lost while reading "
                f"messages: {e}. This is usually a temporary network or mail server problem - "
                f"please re-run the extraction. If it keeps happening, check the mail server's "
                f"connection limits and TLS settings."
            ) from e
        except UnexpectedCommandStatusError as e:
            # imap_tools issues the IMAP UID SEARCH/FETCH lazily, as the generator above is
            # iterated, so a command the server answers with "NO"/"BAD" mid-read surfaces here
            # rather than at login - e.g. 'Response status "OK" expected, but "NO" received.
            # Data: [b'System Error (Failure)']'. imap_tools raises its own error hierarchy
            # (ImapToolsError -> Exception), which is NOT an imaplib.IMAP4.error and not a
            # socket error, so none of the handlers here caught it and it propagated as an
            # opaque internal error. Surface it the way a lost connection already is - as a
            # clear user error carrying the server's own reply.
            # Deliberately narrow: this is only "the mail server rejected an IMAP command".
            # A local disk failure while writing the CSV or an attachment raises a plain
            # OSError, which is unrelated to this hierarchy and still surfaces as before.
            raise UserException(
                f"The IMAP server '{self.config.host}' rejected a command while reading messages: {e}. "
                f"This is usually a temporary mail server problem - please re-run the extraction. "
                f"If it keeps happening, check the search query syntax and the mailbox/folder "
                f"permissions with your mail server administrator."
            ) from e
        except UnicodeError as e:
            raise UserException(
                "UnicodeError Encountered\n\n"
                "An issue commonly associated with the use of diacritics or special "
                "characters in queries has been detected.\n\n"
                "To resolve this:\n"
                "- Remove special characters from your query.\n"
                "- Filter by 'SENDER' or 'KEYWORD'.\n\n"
                "For detailed guidance on IMAP query options, visit:\n"
                "https://help.keboola.com/components/extractors/communication/email-imap/query-syntax/"
            ) from e

        logging.info(f"Processed {count + 1} messages in total.")
        logging.info(f"Processed {len(results) - 1} attachments matching the pattern in total.")
        if count == -1:
            logging.warning("No messages matched the specified filter")

        return results

    def _init_imap_client(self):
        """Initialize the IMAP client - dispatches to OAuth or username/password."""
        if self.component.use_oauth_login:
            self._init_client_from_oauth()
        else:
            self._init_client_from_username_and_pass()

    def _init_client_from_oauth(self):
        """Initialize IMAP client using OAuth authentication."""
        refresh_token = self.component.get_refresh_token()
        access_token = self.component.get_access_token(refresh_token=refresh_token, scopes=MS_IMAP_SCOPE)
        try:
            self._imap_client = MailBox(self.config.host, self.config.port).xoauth2(self.config.user_name, access_token)
        except imaplib.IMAP4.error as e:
            raise UserException(
                f"IMAP OAuth login failed for '{self.config.user_name}' on '{self.config.host}': {e}"
            ) from e
        except socket.gaierror as e:
            raise UserException(f"Failed to connect to IMAP server '{self.config.host}:{self.config.port}': {e}") from e

        imap_folder = self.config.imap_folder or "INBOX"
        self._set_client_inbox(imap_folder)

    def _init_client_from_username_and_pass(self):
        """Initialize IMAP client using username and password authentication."""
        # Validate required fields (host, user, port, password)
        if not self.config.host:
            raise UserException("host is required for IMAP username/password authentication")
        if not self.config.user_name:
            raise UserException("user_name is required")
        if not self.config.password:
            raise UserException("#password is required for IMAP username/password authentication")

        try:
            self._imap_client = MailBox(self.config.host, self.config.port)
        except Exception as e:
            raise UserException(
                f"Failed to login, please check your credentials and connection settings. Details: {e}"
            ) from e

        imap_folder = self.config.imap_folder or "INBOX"
        try:
            self._imap_client.login(
                username=self.config.user_name,
                password=self.config.password,
                initial_folder=imap_folder,
            )
        except MailboxLoginError as e:
            raise UserException(
                f"Failed to login, please check your credentials and connection settings. \nDetails: {e}"
            ) from e
        except (MailboxLoginError, imaplib.IMAP4.error) as e:
            raise UserException("Failed to login, please check your credentials and connection settings.") from e

    def _set_client_inbox(self, imap_folder):
        """Set the IMAP folder to read from."""
        try:
            self._imap_client.folder.set(imap_folder)
        except MailboxFolderSelectError as e:
            raise UserException(f"Failed to login to inbox {imap_folder}. Make sure it exists") from e

    def _filter_attachments_by_pattern(self, msg: MailMessage):
        """Filter message attachments by regex pattern."""
        pattern = self.config.attachment_pattern
        attachments = msg.attachments
        if pattern:
            attachments = [a for a in attachments if re.fullmatch(pattern, a.filename)]

        return attachments

    def _write_message_attachments(self, msg: MailMessage) -> list[FileDefinition]:
        """Write IMAP message attachments to files."""
        attachments = self._filter_attachments_by_pattern(msg)

        results = []
        for a in attachments:
            email_pk = self._build_email_pk(msg)
            normalizer = header_normalizer.get_normalizer(
                NormalizerStrategy.DEFAULT,
                permitted_chars=header_normalizer.PERMITTED_CHARS + ".",
            )
            file_path = normalizer.normalize_header([f"{email_pk}_{a.filename}"])[0]
            file_def = self.component.create_out_file_definition(
                file_path, tags=[f"email_pk: {email_pk}", f"email_date: {msg.date}"]
            )
            with open(file_def.full_path, "wb") as out_file:
                out_file.write(a.payload)
            results.append(file_def)
        return results

    def _write_message_content(self, writer, msg: MailMessage):
        """Write single email message content to CSV."""
        row = self._build_email_row(msg)
        writer.writerow(row)

    def _build_email_row(self, msg: MailMessage):
        """Build email row dict from IMAP MailMessage."""
        row = {
            "pk": self._build_email_pk(msg),
            "uid": msg.uid,
            "mail_box": self.config.user_name,
            "date": msg.date,
            "from": msg.from_,
            "to": ";".join(msg.to),
            "subject": msg.subject,
            "body": msg.text,
            "body_html": msg.html,
            "headers": json.dumps(msg.headers),
            "number_of_attachments": len(msg.attachments),
            "attachment_names": [a.filename for a in msg.attachments],
            "size": msg.size,
        }

        return row

    def _build_email_pk(self, msg: MailMessage):
        """Build primary key hash from IMAP MailMessage."""
        uid = msg.uid
        mail_box = self.config.user_name
        date = str(msg.date)
        from_addr = msg.from_
        to = ";".join(msg.to)
        size = str(msg.size)

        key = "|".join([uid, mail_box, date, from_addr, to, size])
        return hashlib.md5(key.encode()).hexdigest()

    def close(self):
        """Close the IMAP connection."""
        if self._imap_client is not None:
            try:
                self._imap_client.logout()
            except (
                imaplib.IMAP4.error,
                UnexpectedCommandStatusError,
                ssl.SSLError,
                ConnectionError,
                TimeoutError,
            ) as e:
                # LOGOUT is a full round-trip to the mail server, issued after every message
                # has already been read and written. A session the server or the network has
                # since dropped therefore fails here, at teardown. imaplib wraps the socket
                # error as imaplib.IMAP4.abort ("socket error: EOF occurred in violation of
                # protocol"), which is raised outside fetch() and so was matched by none of
                # the handlers there - the run died with an opaque internal error (exit 2)
                # even though the cause is the same transient mail server / network problem
                # a drop mid-read already reports clearly. Surface it the same way: the job
                # still fails, it just fails legibly as a user error (exit 1).
                # Deliberately narrow: only a failed LOGOUT round-trip is reclassified. A
                # successful logout is untouched, and a local error that is not an IMAP,
                # TLS or socket failure (e.g. a plain OSError) still surfaces as before.
                raise UserException(
                    f"The connection to the IMAP server '{self.config.host}' was lost while closing "
                    f"the session: {e}. This is usually a temporary network or mail server problem - "
                    f"please re-run the extraction. If it keeps happening, check the mail server's "
                    f"idle/connection timeout and connection limits."
                ) from e
