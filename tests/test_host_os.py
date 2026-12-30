"""Each promise of host_os.py, on the system the tests run on. Everything stays in temporary folders."""
import ast
import contextlib
import errno
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest import TestCase, main, mock, skipUnless

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_support as support  # noqa: E402
import host_os  # noqa: E402

ROOT = Path(host_os.__file__).parent
WINDOWS = os.name == "nt"
READ = os.O_RDONLY | host_os.O_NOFOLLOW | host_os.O_NONBLOCK | host_os.O_NOCTTY
FOLDER = os.O_RDONLY | host_os.O_DIRECTORY | host_os.O_NOFOLLOW
CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | host_os.O_NOFOLLOW


class HostCase(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # A name with a space and Korean letters, as an account's own folder may have.
        self.temp = Path(temporary.name).resolve() / "내 폴더"
        self.temp.mkdir()

    @staticmethod
    def closed(process):
        """End a helper and let go of its pipes, whatever is still in them."""
        if process.poll() is None:
            process.kill()
        process.wait(10)
        for stream in (process.stdin, process.stdout):
            with contextlib.suppress(OSError):
                stream.close()

    def started(self, process):
        """Wait for the first line of a helper, and see that it is gone after the test."""
        self.addCleanup(self.closed, process)
        line = process.stdout.readline()
        self.assertTrue(line, "the helper did not start")
        return line.strip()


class InterfaceTests(TestCase):
    def test_both_systems_offer_the_same_names(self):
        listed = {}
        for name in ("host_posix.py", "host_windows.py"):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            names = next(ast.literal_eval(node.value) for node in tree.body
                         if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "__all__")
            defined = set()
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                elif isinstance(node, ast.Assign):
                    defined |= {leaf.id for target in node.targets for leaf in ast.walk(target)
                                if isinstance(leaf, ast.Name)}
            self.assertEqual(set(names) - defined, set(), name)
            listed[name] = names
        self.assertEqual(*listed.values())


class PrivateStateTests(HostCase):
    def test_a_new_folder_and_its_files_belong_to_their_owner_alone(self):
        home = self.temp / "state" / "home"
        host_os.private_directory(home)
        support.assert_private(self, home)
        with os.fdopen(host_os.create_private(home / "made.key"), "w", encoding="ascii") as stream:
            stream.write("secret\n")
        support.assert_private(self, home / "made.key")
        data, info = host_os.read_private(home / "made.key", 256)
        self.assertEqual((data.strip(), info.st_nlink), (b"secret", 1))
        with self.assertRaises(FileExistsError):
            host_os.create_private(home / "made.key")
        # What other modules write there with plain functions is private too.
        (home / "plain.json").touch(mode=0o600)
        host_os.check_private(home / "plain.json")

    def test_a_folder_or_file_others_can_open_is_refused(self):
        home = self.temp / "home"
        host_os.private_directory(home)
        key = home / "owner.key"
        os.close(host_os.create_private(key))
        for path, look in ((home, host_os.private_directory), (key, host_os.check_private),
                           (key, lambda path: host_os.read_private(path, 256))):
            support.expose(path)
            with self.assertRaises(host_os.NotPrivate):
                look(path)
            support.close_off(path)
            look(path)

    def test_links_other_names_and_long_files_are_refused(self):
        home = self.temp / "home"
        host_os.private_directory(home)
        key = home / "owner.key"
        with os.fdopen(host_os.create_private(key), "wb") as stream:
            stream.write(b"k" * 100)
        with self.assertRaises(host_os.NotPrivate):
            host_os.read_private(key, 99)
        self.assertEqual(len(host_os.read_private(key, 100)[0]), 100)
        support.link_folder(self.temp / "alias", home)
        with self.assertRaises(host_os.NotPrivate):
            host_os.private_directory(self.temp / "alias")
        self.assertFalse(host_os.plain(self.temp / "alias" / "owner.key"))
        self.assertTrue(host_os.plain(key))
        os.link(key, home / "second.key")
        for name in ("owner.key", "second.key"):
            with self.assertRaises(host_os.NotPrivate):
                host_os.check_private(home / name)
        for look in (host_os.check_private, lambda path: host_os.read_private(path, 9)):
            with self.assertRaises(FileNotFoundError):
                look(home / "missing.key")

    def test_a_file_is_replaced_in_one_step(self):
        target, fresh = self.temp / "settings.json", self.temp / "fresh"
        target.write_text("old", encoding="utf-8")
        fresh.write_text("new", encoding="utf-8")
        host_os.replace_file(fresh, target)
        host_os.sync_folder(self.temp)
        self.assertEqual((target.read_text(encoding="utf-8"), fresh.exists()), ("new", False))


class LockTests(HostCase):
    def test_one_holder_at_a_time_across_processes_and_a_dead_holder_lets_go(self):
        path = self.temp / "server.lock"
        host_os.private_directory(self.temp / "home")
        path = self.temp / "home" / "server.lock"
        with host_os.Lock(path):
            support.assert_private(self, path)
            self.assertTrue(host_os.locked(path))
            with self.assertRaises(BlockingIOError):
                host_os.Lock(path)
        self.assertFalse(host_os.locked(path))
        holder = support.python(support.HOLDER, path)
        self.started(holder)
        self.assertTrue(host_os.locked(path))
        with self.assertRaises(BlockingIOError):
            host_os.Lock(path)
        holder.kill()
        holder.wait(10)
        self.assertTrue(support.until(lambda: not host_os.locked(path)))

    def test_a_lock_file_with_another_name_is_refused(self):
        host_os.private_directory(self.temp / "home")
        path = self.temp / "home" / "server.lock"
        host_os.Lock(path).close()
        os.link(path, self.temp / "home" / "other.lock")
        with self.assertRaises(host_os.NotPrivate):
            host_os.Lock(path)

    def test_a_folder_is_held_for_one_change(self):
        source = ("import os,sys,host_os\nfd=host_os.open(sys.argv[1],os.O_RDONLY|host_os.O_DIRECTORY)\n"
                  "with host_os.folder_lock(fd,fd):\n print('held',flush=True)\n sys.stdin.read()\n"
                  "print('free',flush=True)\nsys.stdin.close()\n")
        folder = host_os.open(self.temp, FOLDER)
        self.addCleanup(os.close, folder)
        with host_os.folder_lock(folder, folder):
            pass
        other = support.python(source, self.temp)
        self.started(other)
        with self.assertRaises(BlockingIOError):
            with host_os.folder_lock(folder):
                self.fail("the folder was held")
        other.stdin.close()
        self.assertEqual(other.stdout.readline().strip(), "free")
        with host_os.folder_lock(folder):
            pass


class FolderTests(HostCase):
    def setUp(self):
        super().setUp()
        self.folder = self.temp / "project"
        self.folder.mkdir()
        self.outside = self.temp / "outside"
        self.outside.mkdir()
        (self.outside / "secret.md").write_text("outside", encoding="utf-8")
        self.fd = host_os.open(self.folder, FOLDER)
        self.addCleanup(lambda: os.close(self.fd))

    def write(self, name, data=b"text"):
        fd = host_os.open(name, CREATE, 0o600, dir_fd=self.fd)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)

    def read(self, name):
        fd = host_os.open(name, READ, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as stream:
            return stream.read()

    def test_the_way_to_a_folder_is_opened_name_by_name(self):
        fd, names = host_os.top(str(self.folder))
        for name in names:
            below = host_os.open(name, FOLDER, dir_fd=fd)
            os.close(fd)
            fd = below
        try:
            self.assertTrue(os.path.samestat(os.fstat(fd), os.stat(self.folder)))
        finally:
            os.close(fd)

    def test_files_are_made_read_listed_and_removed_below_the_open_folder(self):
        self.write("설명 1.md", b"a\nb\r\n")
        self.assertEqual(self.read("설명 1.md"), b"a\nb\r\n")  # bytes as they are, line ends included
        with self.assertRaises(FileExistsError):
            self.write("설명 1.md")
        host_os.mkdir("src", 0o700, dir_fd=self.fd)
        with self.assertRaises(FileExistsError):
            host_os.mkdir("src", 0o700, dir_fd=self.fd)
        with host_os.scandir(self.fd) as entries:
            found = {entry.name: entry.stat(follow_symlinks=False) for entry in entries}
        self.assertEqual(sorted(found), ["src", "설명 1.md"])
        self.assertTrue(os.path.samestat(found["src"], os.stat(self.folder / "src")))
        info = host_os.stat("설명 1.md", dir_fd=self.fd, follow_symlinks=False)
        self.assertEqual((info.st_size, info.st_nlink), (5, 1))
        self.assertTrue(host_os.changeable(info))
        (self.folder / "src" / "in.md").touch()
        with self.assertRaises(OSError) as refused:
            host_os.rmdir("src", dir_fd=self.fd)
        self.assertIn(refused.exception.errno, (errno.ENOTEMPTY, errno.EEXIST))
        (self.folder / "src" / "in.md").unlink()
        host_os.rmdir("src", dir_fd=self.fd)
        host_os.unlink("설명 1.md", dir_fd=self.fd)
        self.assertEqual(list(self.folder.iterdir()), [])
        for look in (self.read, lambda name: host_os.stat(name, dir_fd=self.fd, follow_symlinks=False),
                     lambda name: host_os.unlink(name, dir_fd=self.fd)):
            with self.assertRaises(FileNotFoundError):
                look("설명 1.md")

    def test_no_link_is_followed(self):
        support.link_folder(self.folder / "way", self.outside)
        self.assertEqual((self.folder / "way" / "secret.md").read_text(encoding="utf-8"), "outside")
        with self.assertRaises(OSError):
            host_os.open("way", FOLDER, dir_fd=self.fd)
        import stat
        self.assertTrue(stat.S_ISLNK(host_os.stat("way", dir_fd=self.fd, follow_symlinks=False).st_mode))
        with host_os.scandir(self.fd) as entries:
            self.assertFalse(stat.S_ISDIR(next(iter(entries)).stat(follow_symlinks=False).st_mode))
        try:
            os.symlink(self.outside / "secret.md", self.folder / "file.md")
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:  # this account may not make symbolic links
                raise
        else:
            with self.assertRaises(OSError):
                self.read("file.md")
            with self.assertRaises(OSError):
                host_os.open("file.md", CREATE, 0o600, dir_fd=self.fd)
        self.assertEqual((self.outside / "secret.md").read_text(encoding="utf-8"), "outside")

    def test_a_folder_swapped_for_a_link_does_not_lead_a_change_elsewhere(self):
        (self.folder / "src").mkdir()
        inner = host_os.open("src", FOLDER, dir_fd=self.fd)
        try:
            os.rename(self.folder / "src", self.folder / "moved")
            support.link_folder(self.folder / "src", self.outside)
            fd = host_os.open("new.md", CREATE, 0o600, dir_fd=inner)
            os.close(fd)
        finally:
            os.close(inner)
        self.assertEqual([path.name for path in (self.folder / "moved").iterdir()], ["new.md"])
        self.assertEqual([path.name for path in self.outside.iterdir()], ["secret.md"])

    def test_a_name_is_never_a_path(self):
        if WINDOWS:  # elsewhere os itself takes a path here, and the callers check each name first
            for name in ("../outside/new.md", "..\\outside\\new.md", "..", "src/new.md", "new.md:stream", ""):
                with self.subTest(name=name), self.assertRaises(OSError):
                    os.close(host_os.open(name, CREATE, 0o600, dir_fd=self.fd))
            self.assertEqual([path.name for path in self.outside.iterdir()], ["secret.md"])
            for name in ("nul", "NUL.txt", "com1.md", "aux.tar.gz", "con .txt"):
                self.assertFalse(host_os.usable_name(name), name)
            with self.assertRaises(OSError):  # an absolute path does not reach into another file either
                host_os.create_private(self.outside / "secret.md:note")
            # The checks of a name go by its letters. No other letter opens a file spelled with these.
            (self.folder / "kis.md").touch()
            for name in ("k\u0131s.md", "ki\u017f.md", "\u212ais.md"):
                with self.subTest(name=ascii(name)), self.assertRaises(FileNotFoundError):
                    self.read(name)
        for name in ("null.txt", "console.md", "com10.txt", "설명.md"):
            self.assertTrue(host_os.usable_name(name), name)

    def test_publishing_gives_a_second_name_or_replaces_the_first(self):
        self.write("temp", b"one")
        host_os.link("temp", "a.md", src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
        with self.assertRaises(FileExistsError):
            host_os.link("temp", "a.md", src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
        host_os.unlink("temp", dir_fd=self.fd)
        self.assertEqual(host_os.stat("a.md", dir_fd=self.fd, follow_symlinks=False).st_nlink, 1)
        # The new file is still open for writing while it takes the place of the old one, as the file tools do it.
        fd = host_os.open("temp", CREATE, 0o600, dir_fd=self.fd)
        try:
            os.write(fd, b"two")
            old = host_os.stat("a.md", dir_fd=self.fd, follow_symlinks=False)
            host_os.copy_access(fd, "a.md", old, dir_fd=self.fd)
            host_os.replace("temp", "a.md", src_dir_fd=self.fd, dst_dir_fd=self.fd)
        finally:
            os.close(fd)
        host_os.sync_folder(self.fd)
        self.assertEqual((self.read("a.md"), [path.name for path in self.folder.iterdir()]), (b"two", ["a.md"]))

    def test_a_replaced_file_keeps_who_may_open_it(self):
        self.write("shared.md")
        host_os.private_directory(self.temp / "home")
        support.expose(self.folder / "shared.md")
        self.write("temp")
        fd = host_os.open("next", CREATE, 0o600, dir_fd=self.fd)
        try:
            host_os.copy_access(fd, "shared.md", host_os.stat("shared.md", dir_fd=self.fd, follow_symlinks=False),
                                dir_fd=self.fd)
        finally:
            os.close(fd)
        if WINDOWS:
            def entries(name):  # after the path, one per line, indented by the length of that path
                listed = subprocess.run(["icacls", str(self.folder / name)], capture_output=True, check=True).stdout
                return listed.split(os.fsencode(name), 1)[1].split(b"\r\n\r\n")[0].split()

            self.assertIn(b"Everyone:(R)", entries("shared.md"))
            self.assertEqual(entries("next"), entries("shared.md"))
        else:
            self.assertEqual((self.folder / "next").stat().st_mode & 0o777, 0o644)

    def test_a_move_never_lands_on_a_taken_name(self):
        self.write("a.md", b"a")
        self.write("b.md", b"b")
        (self.folder / "src").mkdir()
        (self.folder / "src" / "in.md").touch()
        inner = host_os.open("src", FOLDER, dir_fd=self.fd)
        try:
            with self.assertRaises(FileExistsError):
                host_os.rename_new("a.md", "b.md", src_dir_fd=self.fd, dst_dir_fd=self.fd)
            with self.assertRaises(FileExistsError):
                host_os.rename_new("a.md", "src", src_dir_fd=self.fd, dst_dir_fd=self.fd)
            host_os.rename_new("a.md", "c.md", src_dir_fd=self.fd, dst_dir_fd=inner)
        finally:
            os.close(inner)
        host_os.rename_new("src", "lib", src_dir_fd=self.fd, dst_dir_fd=self.fd)
        self.assertEqual(sorted(path.name for path in (self.folder / "lib").iterdir()), ["c.md", "in.md"])
        self.assertEqual(self.read("b.md"), b"b")

    def test_a_project_is_an_ordinary_folder(self):
        self.assertEqual(host_os.project_root(str(self.folder)), str(self.folder))
        home = os.path.expanduser("~")
        refused = [home, os.path.dirname(home), str(self.folder) + os.sep + "..", "relative", "",
                   str(self.temp / ".hidden" / "x"), str(self.folder) + "\0"]
        if WINDOWS:
            refused += [Path(home).anchor, os.environ["SystemRoot"], os.environ["ProgramFiles"] + "\\x",
                        "\\\\server\\share\\x", "\\\\?\\" + str(self.folder)]
        else:
            refused += ["/", "/tmp", "/etc/x", "//net/x", "/dev/x"]
        for path in refused:
            with self.subTest(path=path):
                self.assertIsNone(host_os.project_root(path))


class ProcessTests(HostCase):
    def setUp(self):
        super().setUp()
        self.home = self.temp / "home"
        host_os.private_directory(self.home)
        self.lock, self.child = self.home / "profile.lock", self.home / "child.lock"
        self.env = {**host_os.environment(("PATH",)), "PYTHONPATH": str(ROOT)}

    def helper(self, ending):
        """Source of a helper that starts a child, which holds a lock while it lives, and then goes on as told."""
        return ("import subprocess,sys,host_os\n"
                "child=subprocess.Popen([sys.executable,'-c'," + repr(support.HOLDER) + ",sys.argv[1]],"
                "stdin=subprocess.PIPE,stdout=subprocess.PIPE)\n"
                "print(child.stdout.readline().decode().strip(),flush=True)\n" + ending)

    def tree(self, ending, lock):
        tree = host_os.Tree([sys.executable, "-c", self.helper(ending), str(self.child)], lock, cwd=self.home,
                            env=self.env)
        self.addCleanup(self.closed, tree)
        self.addCleanup(tree.stop)
        self.assertEqual(tree.stdout.readline().strip(), b"held")
        self.assertTrue(host_os.locked(self.child))
        return tree

    def test_a_stopped_tree_leaves_nothing_behind(self):
        with host_os.Lock(self.lock) as lock:
            # A helper that ignores the end of its input is ended all the same.
            tree = self.tree("import time\nwhile True: time.sleep(60)\n", lock)
            tree.stop(idle=False)
            self.assertIsNotNone(tree.poll())
            self.assertFalse(host_os.locked(self.child))
            tree.stop()
        self.assertFalse(host_os.locked(self.lock))

    def test_a_helper_is_asked_first_and_may_tidy_up(self):
        note = self.home / "tidied"
        with host_os.Lock(self.lock) as lock:
            tree = self.tree("sys.stdin.read()\nopen(" + repr(str(note)) + ",'w').close()\n", lock)
            tree.stop(polite=True)
        self.assertTrue(note.exists())
        self.assertFalse(host_os.locked(self.child))

    def test_the_lock_outlives_every_process_of_a_helper_that_crashed(self):
        lock = host_os.Lock(self.lock)
        tree = self.tree("sys.stdin.readline()\nimport os\nos._exit(9)\n", lock)
        lock.close()  # only the supervisor holds it now
        with self.assertRaises(BlockingIOError):
            host_os.Lock(self.lock)
        tree.stdin.write(b"go\n")
        tree.stdin.flush()
        freed = []

        def free():
            try:
                freed.append(host_os.Lock(self.lock))
            except BlockingIOError:
                return False
            return True

        self.assertTrue(support.until(free))
        self.assertFalse(host_os.locked(self.child))
        freed[0].close()

    def test_the_tree_ends_when_this_program_is_killed(self):
        owner = support.python(
            "import sys,host_os\nlock=host_os.Lock(sys.argv[1])\n"
            "env=host_os.environment(('PATH','PYTHONPATH'))\n"
            "tree=host_os.Tree([sys.executable,'-c',sys.argv[3],sys.argv[2]],lock,env=env)\n"
            "print(tree.stdout.readline().decode().strip(),flush=True)\nsys.stdin.read()\n",
            self.lock, self.child, self.helper("sys.stdin.read()\n"))
        self.assertEqual(self.started(owner), "held")
        self.assertTrue(host_os.locked(self.lock) and host_os.locked(self.child))
        owner.kill()
        owner.wait(10)
        self.assertTrue(support.until(lambda: not host_os.locked(self.lock)))
        self.assertFalse(host_os.locked(self.child))

    @skipUnless(shutil.which("node"), "only Node hands a helper a pipe on descriptor 3")
    def test_a_detached_command_outlives_the_tree_and_ends_with_its_input(self):
        note = self.home / "note"
        detached = ("import sys\nprint('up',flush=True)\nsys.stdin.read()\n"
                    "open(sys.argv[1],'w').close()\n")
        source = ("const {spawn}=require('node:child_process');"
                  "const [first,...rest]=" + json.dumps(host_os.DETACH) + ";"
                  "const child=spawn(first,[...rest,...process.argv.slice(1)],{stdio:['ignore','pipe','ignore','pipe'],"
                  "detached:true,windowsHide:true});child.stdout.once('data',()=>console.log('up'));"
                  "setInterval(()=>{},1000);")
        with host_os.Lock(self.lock) as lock:
            tree = host_os.Tree([shutil.which("node"), "-e", source, sys.executable, "-c", detached, str(note)],
                                lock, cwd=self.home, env=self.env)
            self.addCleanup(self.closed, tree)
            self.addCleanup(tree.stop)
            self.assertEqual(tree.stdout.readline().strip(), b"up")
            self.assertFalse(note.exists())
            tree.stop(idle=False)
        self.assertTrue(support.until(note.exists), "the detached command went down with the tree")
        if WINDOWS:
            # The venv launcher also holds the working directory until the interpreter exits.
            def released():
                try:
                    self.home.rename(self.temp / "released")
                except PermissionError:
                    return False
                return True

            self.assertTrue(support.until(released), "the detached command still holds its working directory")

    def test_a_full_pipe_can_be_given_up_and_a_quiet_one_waited_for(self):
        deaf = support.python("import time\nprint('up',flush=True)\ntime.sleep(60)\n")
        self.started(deaf)
        began = time.monotonic()
        self.assertFalse(host_os.write_pipe(deaf.stdin.buffer, b"x" * (1 << 22), lambda: time.monotonic() > began + .3))
        self.assertLess(time.monotonic() - began, 5)
        self.assertFalse(host_os.readable(deaf.stdout.buffer, .05))
        deaf.kill()
        self.assertTrue(host_os.readable(deaf.stdout.buffer, 10))  # ended: a read says so at once
        echo = support.python("import sys\nfor line in sys.stdin: print(line,end='',flush=True)\n")
        self.addCleanup(lambda: (echo.stdin.close(), echo.stdout.close(), echo.wait(10)))
        self.assertTrue(host_os.write_pipe(echo.stdin.buffer, "안녕\n".encode(), lambda: False))
        self.assertTrue(host_os.readable(echo.stdout.buffer, 10))
        self.assertEqual(echo.stdout.readline(), "안녕\n")

    def test_a_server_ends_in_order_when_asked_to(self):
        source = ("import host_os\ndef stop(*_): raise KeyboardInterrupt\nhost_os.on_stop(stop)\n"
                  "try:\n print('up',flush=True)\n host_os.wait_for_stop()\n"
                  "except KeyboardInterrupt: print('ended',flush=True)\n")
        ways = [signal.CTRL_BREAK_EVENT] if WINDOWS else [signal.SIGTERM, signal.SIGHUP]
        for way in ways:
            with self.subTest(way=way):
                own = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {}
                server = support.python(source, **own)
                self.assertEqual(self.started(server), "up")
                server.send_signal(way)
                self.assertEqual(server.stdout.readline().strip(), "ended")
                self.assertEqual(server.wait(10), 0)

    def test_a_port_has_one_listener(self):
        with socket.socket() as mine, socket.socket() as other:
            host_os.exclusive_port(mine)
            mine.bind(("127.0.0.1", 0))
            mine.listen()
            # What Python's own HTTP server asks for. On Windows it means to share the port.
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                other.bind(mine.getsockname())

    def test_a_restarted_server_gets_its_port_back(self):
        def serve(port):
            listener = socket.socket()
            self.addCleanup(listener.close)
            host_os.exclusive_port(listener)
            listener.bind(("127.0.0.1", port))
            listener.listen()
            return listener

        listener = serve(0)
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), 10) as client:
            answer, _ = listener.accept()
            answer.sendall(b"bye")
            answer.close()  # the server closes first, so its side of the connection lingers
            self.assertEqual(client.makefile("rb").read(), b"bye")
        listener.close()
        self.assertEqual(serve(port).getsockname()[1], port)


class ComputerTests(HostCase):
    def test_redirected_text_is_utf8_whatever_the_code_page(self):
        source = "import sys,host_os\nhost_os.utf8_streams()\nprint(sys.stdin.read()+' ★ 한국어')\n"
        for given in ("안녕 · 😀", "\ufeff안녕 · 😀") if WINDOWS else ("안녕 · 😀",):
            env = {**os.environ, "PYTHONPATH": str(ROOT)}
            for name in ("PYTHONIOENCODING", "PYTHONUTF8"):
                env.pop(name, None)
            done = subprocess.run([sys.executable, "-c", source], input=given.encode(), stdout=subprocess.PIPE,
                                  env=env, check=True, timeout=30)
            self.assertEqual(done.stdout.decode("utf-8").strip(), "안녕 · 😀 ★ 한국어")

    def install(self, folder):
        script = folder / "show args.py"
        script.write_text("import json,sys\nprint(json.dumps(sys.argv[1:]))\nraise SystemExit(3)\n", encoding="utf-8")
        name, data = host_os.launcher("show2cli", sys.executable, str(script))
        path = folder / name
        path.write_bytes(data)
        path.chmod(0o755)
        return path

    def test_an_installed_command_runs_from_every_shell(self):
        words = ["a b", "한글", "x=1&2"]
        # The second has letters that the console's code page may lack.
        for folder in (self.temp.parent / "bin %1", self.temp / "홍길동 100%"):
            folder.mkdir()
            path = self.install(folder)
            for shell in support.shells():
                with self.subTest(folder=folder.name, shell=shell[0]):
                    if shell[0] in ("powershell", "pwsh"):
                        quoted = " ".join("'" + word + "'" for word in (str(path), *words[:2]))
                        line, said = "& " + quoted + "; exit $LASTEXITCODE", words[:2]
                    else:
                        quoted = " ".join('"' + word + '"' for word in (str(path), *words))
                        line, said = '"' + quoted + '"' if WINDOWS else quoted, words
                    done = (subprocess.run(" ".join(shell) + " " + line, capture_output=True, timeout=60)
                            if shell[0] == "cmd" else
                            subprocess.run([*shell, line], capture_output=True, timeout=60))
                    self.assertEqual((done.returncode, support.loads(done.stdout.decode("ascii"))),
                                     (3, said), done.stderr)
            if WINDOWS:  # the console still reads and writes in the code page it had
                before, _, after = subprocess.run(f'cmd /d /s /c "chcp & "{path}" & chcp"', capture_output=True,
                                                  timeout=60).stdout.strip().splitlines()
                self.assertEqual(after, before)

    def test_a_printed_command_can_be_pasted(self):
        script = self.temp / "say.py"
        script.write_text("import json,sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}):
            line = host_os.command(str(script), "manage", "--home", str(self.temp))
            for shell in support.shells():
                if shell[0] == "cmd" and line.startswith("& "):
                    continue  # the interpreter is not on PATH by its short name, and only PowerShell takes this
                with self.subTest(shell=shell[0], line=line):
                    done = (subprocess.run(" ".join(shell) + ' "' + line + '"', capture_output=True, timeout=60)
                            if shell[0] == "cmd" else
                            subprocess.run([*shell, line], capture_output=True, timeout=60))
                    self.assertEqual(done.returncode, 0, (line, done.stderr))
                    self.assertEqual(support.loads(done.stdout.decode("ascii")), ["manage", "--home", str(self.temp)])

    def test_a_program_in_the_current_folder_is_not_run_for_an_installed_one(self):
        self.addCleanup(os.chdir, os.getcwd())
        project, installed = self.temp / "project", self.temp / "installed"
        endings = (".cmd", ".exe") if WINDOWS else ("",)
        for folder in (project, installed):
            folder.mkdir()
        for ending in endings:
            shutil.copyfile(sys.executable, project / ("tool2api" + ending))
            (project / ("tool2api" + ending)).chmod(0o755)
        os.chdir(project)
        with mock.patch.dict(os.environ, {"PATH": str(installed)}):
            self.assertIsNone(host_os.which("tool2api"))
            shutil.copyfile(sys.executable, installed / ("tool2api" + endings[-1]))
            (installed / ("tool2api" + endings[-1])).chmod(0o755)
            self.assertEqual(os.path.normcase(host_os.which("tool2api")),
                             os.path.normcase(installed / ("tool2api" + endings[-1])))
        self.assertEqual(os.path.normcase(host_os.which("tool2api", installed)),
                         os.path.normcase(installed / ("tool2api" + endings[-1])))

    def test_programs_are_found_where_the_system_says(self):
        found = host_os.find_chromium()
        if found is not None:
            self.assertTrue(os.path.isabs(found) and os.path.isfile(found))
        name = "aside.exe" if WINDOWS else "aside"
        bin_dir = (self.temp / "current") if WINDOWS else (self.temp / ".local" / "bin")
        bin_dir.mkdir(parents=True)
        shutil.copyfile(sys.executable, bin_dir / name)
        (bin_dir / name).chmod(0o755)
        home = {"ASIDE_CLI_INSTALL_DIR": str(self.temp)} if WINDOWS else {"HOME": str(self.temp)}
        with mock.patch.dict(os.environ, {"PATH": str(self.temp), **home}):
            self.assertEqual(host_os.find_aside(), str(bin_dir / name))
        with mock.patch.dict(os.environ, {"PATH": str(self.temp), "ASIDE_CLI_INSTALL_DIR": str(self.temp / "none"),
                                          "HOME": str(self.temp / "none")}):
            self.assertIsNone(host_os.find_aside())


if __name__ == "__main__":
    main()
