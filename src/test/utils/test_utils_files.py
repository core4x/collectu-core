import errno
import os
import stat
import tempfile
import unittest
from unittest import mock

# Internal imports.
import utils.files
from test.helpers import full_disk


class TestWriteText(unittest.TestCase):
    """
    write_text replaces a file as a whole: whatever goes wrong, the file holds either the old content or the new one.
    """

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.path = os.path.join(self.directory, "settings.ini")

    def _write(self, content: str):
        with open(self.path, "w", encoding="utf-8") as file:
            file.write(content)

    def _read(self) -> str:
        with open(self.path, encoding="utf-8") as file:
            return file.read()

    def _assert_only_the_file_is_left(self):
        self.assertEqual(os.listdir(self.directory), ["settings.ini"])

    def test_a_new_file_is_written(self):
        utils.files.write_text(self.path, "name = Prüfstand\n")
        self.assertEqual(self._read(), "name = Prüfstand\n")
        self._assert_only_the_file_is_left()

    def test_an_existing_file_is_replaced(self):
        self._write("old, and longer than the new content")
        utils.files.write_text(self.path, "new")
        self.assertEqual(self._read(), "new")
        self._assert_only_the_file_is_left()

    @unittest.skipUnless(os.name == "posix", "The size of a file can only be limited on posix.")
    def test_an_existing_file_is_kept_if_the_disk_is_full(self):
        self._write("old")
        with full_disk(), self.assertRaises(OSError):
            utils.files.write_text(self.path, "new" * 1000)
        self.assertEqual(self._read(), "old")
        self._assert_only_the_file_is_left()

    def test_an_existing_file_is_kept_if_the_content_can_not_be_encoded(self):
        self._write("old")
        with self.assertRaises(UnicodeEncodeError):
            utils.files.write_text(self.path, "new \ud83d")
        self.assertEqual(self._read(), "old")
        self._assert_only_the_file_is_left()

    @unittest.skipUnless(os.name == "posix", "Windows knows no such permissions.")
    def test_the_permissions_of_the_file_are_kept(self):
        self._write("old")
        os.chmod(self.path, 0o640)
        utils.files.write_text(self.path, "new")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o640)

    @unittest.skipUnless(os.name == "posix" and os.geteuid() == 0, "Only root can do this.")
    def test_the_owner_of_the_file_is_kept(self):
        """
        An app running as root in a container writes into the directories of a user of the host.
        """
        self._write("old")
        os.chown(self.path, 1234, 2345)
        utils.files.write_text(self.path, "new")
        self.assertEqual((os.stat(self.path).st_uid, os.stat(self.path).st_gid), (1234, 2345))

    @unittest.skipUnless(os.name == "posix", "Creating a link needs a privilege on Windows.")
    def test_a_link_stays_a_link(self):
        os.mkdir(os.path.join(self.directory, "shared"))
        target = os.path.join(self.directory, "shared", "press.ini")
        os.symlink(target, self.path)

        utils.files.write_text(self.path, "new")

        self.assertTrue(os.path.islink(self.path))
        with open(target, encoding="utf-8") as file:
            self.assertEqual(file.read(), "new")

    def test_a_file_which_can_not_be_replaced_is_written_in_place(self):
        """
        A single file mounted into a container can be written, but not replaced: EBUSY.
        """
        self._write("old")
        with mock.patch.object(os, "replace", side_effect=OSError(errno.EBUSY, "Device or resource busy")):
            utils.files.write_text(self.path, "new")
        self.assertEqual(self._read(), "new")
        self._assert_only_the_file_is_left()

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "Root may write into every directory.")
    def test_a_file_in_a_directory_which_can_not_be_written_is_written_in_place(self):
        self._write("old")
        os.chmod(self.directory, 0o500)
        self.addCleanup(os.chmod, self.directory, 0o700)
        utils.files.write_text(self.path, "new")
        self.assertEqual(self._read(), "new")


if __name__ == '__main__':
    unittest.main()
