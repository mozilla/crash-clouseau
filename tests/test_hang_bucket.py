# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Bug 2073349: a shutdown hang's AWAITED WORK, and the BUCKET bug filed for it.

    DATABASE_URL=sqlite:// REDIS_URL=redis://localhost:6379/0 \\
        uv run python -m unittest tests.test_hang_bucket

The report's main thread waited in `nsThreadPool::ShutdownWithTimeout` for `BgIOThreadPool`;
thread 25 of the same minidump, `BgIOThreadPool #510`, was in `SuggestStore::ingest ->
RemoteSettingsClient::sync -> viaduct::Client::send_sync`. The analysis explained the wait, the
bug carried the signature that bug 1866944 (the [meta]) already holds, and :jstutte asked us to
stop filing catch-alls (2073349 c1) and to learn it (2069191 c5). Four things are pinned here:

  1. `hang.awaited_summary` -- the awaited thread, its bucket and its title, from the dump;
  2. `triage._awaited_work_lines` -- the fact in front of both models;
  3. `orchestrator._apply_hang_wait_gate` -- an `actionable` mechanism that is the wait abstains;
  4. the BUCKET bug: `report_bug.build_bug_preview`, `bugzilla_apply.autofile_bug` and the
     spike filer file it named for its cause, without the signature, blocking the tracker.
"""
import os
import unittest
from unittest import mock

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

from crashclouseau import bugzilla_apply, hang, report_bug, spike_report  # noqa: E402
from crashclouseau.agent import orchestrator as orch, spike_escalation as se, triage  # noqa: E402
from crashclouseau.agent.schema import (  # noqa: E402
    AbstainKind, Candidate, Claim, Confidence, Decision, Dossier, RefCitation, Verdict,
)
from crashclouseau.agent.spike_agent import SpikeFindings  # noqa: E402
from tests.test_autofile import _PREVIEW, _Base, _bug  # noqa: E402
from tests.test_spike_escalation import _FilerBase, _esc  # noqa: E402

import importlib.util  # noqa: E402

_BB_SPEC = importlib.util.spec_from_file_location(
    "backfill_bucket", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    "bin", "backfill_bucket.py"))
backfill = importlib.util.module_from_spec(_BB_SPEC)
_BB_SPEC.loader.exec_module(backfill)

_REV = "hg:hg.mozilla.org/releases/mozilla-release:{}:36f485dbc605"


def _f(function, module="XUL", path=None, line=None):
    frame = {"function": function, "module": module}
    if path:
        frame["file"] = _REV.format(path)
        frame["line"] = line or 1
    return frame


# Crash 37d5021a-d0d8-4a25-ad5d-992110260918 (release 155.0.1, macOS), in shape.
_MAIN = {"thread_name": "MainThread", "frames": [
    _f("__psynch_cvwait", "libsystem_kernel.dylib"),
    _f("_pthread_cond_wait", "libsystem_pthread.dylib"),
    _f("mozilla::detail::ConditionVariableImpl::wait(mozilla::detail::MutexImpl&)",
       "libmozglue.dylib", "mozglue/misc/ConditionVariable_posix.cpp", 92),
    _f("mozilla::TaskController::GetRunnableForMTTask(bool)", "XUL",
       "xpcom/threads/TaskController.cpp", 772),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "XUL", "xpcom/threads/nsThreadUtils.cpp", 471),
    _f("nsThreadPool::ShutdownWithTimeout(int)", "XUL", "xpcom/threads/nsThreadPool.cpp", 615),
    _f("nsThreadManager::ShutdownNonMainThreads()", "XUL", "xpcom/threads/nsThreadManager.cpp",
       390),
    _f("mozilla::ShutdownXPCOM(nsIServiceManager*)", "XUL", "xpcom/build/XPCOMInit.cpp", 592),
    _f("XREMain::XRE_main(int, char**, mozilla::BootstrapConfig const&)", "XUL",
       "toolkit/xre/nsAppRunner.cpp", 6639),
]}
_AS = "third_party/application-services/components/"
_SUGGEST = {"thread_name": "BgIOThreadPool #510", "frames": [
    _f("__psynch_cvwait", "libsystem_kernel.dylib"),
    _f("_pthread_cond_wait", "libsystem_pthread.dylib"),
    _f("pollster::Signal::wait", "XUL", "third_party/rust/pollster/src/lib.rs", 69),
    _f("viaduct::client::Client::send_sync", "XUL", _AS + "viaduct/src/client.rs", 70),
    _f("viaduct::Request::send", "XUL", _AS + "viaduct/src/lib.rs", 102),
    _f("remote_settings::client::ViaductApiClient::make_request", "XUL",
       _AS + "remote_settings/src/client.rs", 654),
    _f("remote_settings::client::RemoteSettingsClient<C>::perform_sync_operation", "XUL",
       _AS + "remote_settings/src/client.rs", 367),
    _f("remote_settings::client::RemoteSettingsClient<C>::sync", "XUL",
       _AS + "remote_settings/src/client.rs", 383),
    _f("remote_settings::RemoteSettingsClient::sync", "XUL", _AS + "remote_settings/src/lib.rs",
       190),
    _f("suggest::store::SuggestStoreInner<S>::ingest", "XUL", _AS + "suggest/src/store.rs", 636),
    _f("uniffi_suggest_fn_method_suggeststore_ingest", "XUL", _AS + "suggest/src/store.rs", 176),
    _f("mozilla::uniffi::ScaffoldingCallHandlerUniffiSuggestFnMethodSuggeststoreIngest::"
       "MakeRustCall(mozilla::uniffi::RustCallStatus*)", "XUL",
       "toolkit/components/uniffi-js/GeneratedScaffolding.cpp", 12502),
    _f("mozilla::detail::RunnableFunction<mozilla::uniffi::UniffiSyncCallHandler::"
       "CallAsyncWrapper(std::__1::unique_ptr<mozilla::uniffi::UniffiSyncCallHandler>, "
       "mozilla::dom::GlobalObject const&)::$_0>::Run()", "XUL", "xpcom/threads/nsThreadUtils.h",
       535),
    _f("nsThreadPool::Run()", "XUL", "xpcom/threads/nsThreadPool.cpp", 442),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "XUL", "xpcom/threads/nsThreadUtils.cpp", 471),
    _f("mozilla::ipc::MessagePumpForNonMainThreads::Run(base::MessagePump::Delegate*)", "XUL",
       "ipc/glue/MessagePump.cpp", 297),
    _f("MessageLoop::Run()", "XUL", "ipc/chromium/src/base/message_loop.cc", 363),
    _f("nsThread::ThreadFunc(void*)", "XUL", "xpcom/threads/nsThread.cpp", 375),
    _f("_pt_root", "libnss3.dylib", "nsprpub/pr/src/pthreads/ptthread.c", 191),
    _f("_pthread_start", "libsystem_pthread.dylib"),
    _f("thread_start", "libsystem_pthread.dylib"),
]}
_IDLE_POOL = {"thread_name": "BgIOThreadPool #3", "frames": [
    _f("__psynch_cvwait", "libsystem_kernel.dylib"),
    _f("_pthread_cond_wait", "libsystem_pthread.dylib"),
    _f("mozilla::detail::ConditionVariableImpl::wait_for(mozilla::detail::MutexImpl&, "
       "mozilla::BaseTimeDuration<mozilla::TimeDurationValueCalculator> const&)",
       "libmozglue.dylib", "mozglue/misc/ConditionVariable_posix.cpp", 120),
    _f("nsThreadPool::Run()", "XUL", "xpcom/threads/nsThreadPool.cpp", 442),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "XUL", "xpcom/threads/nsThreadUtils.cpp", 471),
    _f("mozilla::ipc::MessagePumpForNonMainThreads::Run(base::MessagePump::Delegate*)", "XUL",
       "ipc/glue/MessagePump.cpp", 297),
    _f("MessageLoop::Run()", "XUL", "ipc/chromium/src/base/message_loop.cc", 363),
    _f("nsThread::ThreadFunc(void*)", "XUL", "xpcom/threads/nsThread.cpp", 375),
    _f("_pt_root", "libnss3.dylib"), _f("_pthread_start", "libsystem_pthread.dylib"),
    _f("thread_start", "libsystem_pthread.dylib"),
]}
# A Linux worker blocked on the printer mutex (3edb8139, the CUPS bucket): the name is what
# Linux leaves of `BgIOThreadPool #4`, and a mutex wait is not idle.
_CUPS_MUTEX = {"thread_name": "BgIOThr~Pool #4", "frames": [
    _f("__GI___lll_lock_wait", "libc.so.6"),
    _f("___pthread_mutex_lock", "libc.so.6"),
    _f("mozilla::RecursiveMutex::LockInternal()", "libxul.so", "xpcom/threads/RecursiveMutex.cpp",
       50),
    _f("nsPrinterCUPS::IsCUPSVersionAtLeast(unsigned long, unsigned long, unsigned long) const",
       "libxul.so", "widget/nsPrinterCUPS.cpp", 120),
    _f("nsPrinterCUPS::SupportsColor() const", "libxul.so", "widget/nsPrinterCUPS.cpp", 200),
    _f("mozilla::detail::RunnableFunction<mozilla::SpawnPrintBackgroundTask<nsPrinterBase, "
       "bool, >(nsPrinterBase&, mozilla::dom::Promise&)::$_0>::Run()", "libxul.so",
       "xpcom/threads/nsThreadUtils.h", 535),
    _f("nsThreadPool::Run()", "libxul.so", "xpcom/threads/nsThreadPool.cpp", 442),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "libxul.so", "xpcom/threads/nsThreadUtils.cpp",
       471),
    _f("nsThread::ThreadFunc(void*)", "libxul.so", "xpcom/threads/nsThread.cpp", 375),
    _f("_pt_root", "libnspr4.so"), _f("start_thread", "libc.so.6"), _f("__clone3", "libc.so.6"),
]}
_SOCKET_IDLE = {"thread_name": "Socket Thread", "frames": [
    _f("NtWaitForSingleObject", "ntdll.dll"), _f("SockWaitForSingleObject", "mswsock.dll"),
    _f("WSPSelect", "mswsock.dll"), _f("select", "ws2_32.dll"),
    _f("_PR_MD_PR_POLL(PRPollDesc*, int, unsigned int)", "nss3.dll",
       "nsprpub/pr/src/md/windows/w32poll.c", 222),
    _f("mozilla::net::nsSocketTransportService::Run()", "xul.dll",
       "netwerk/base/nsSocketTransportService2.cpp", 1224),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "xul.dll", "xpcom/threads/nsThreadUtils.cpp", 471),
    _f("nsThread::ThreadFunc(void*)", "xul.dll", "xpcom/threads/nsThread.cpp", 375),
    _f("thread_start<unsigned int (__cdecl*)(void *),1>", "ucrtbase.dll"),
    _f("BaseThreadInitThunk", "kernel32.dll"), _f("RtlUserThreadStart", "ntdll.dll"),
]}
_AUDIO = {"thread_name": "BackgroundThreadPool #2", "frames": [
    _f("NtAlpcConnectPortEx", "ntdll.dll"),
    _f("LRPC_CASSOCIATION::AlpcConnect(int, unsigned long, int, void*, int*)", "rpcrt4.dll"),
    _f("NdrClientCall4", "rpcrt4.dll"),
    _f("CDeviceEnumerator::FinalConstruct(void)", "MMDevAPI.dll"),
    _f("CoCreateInstance(_GUID const&, IUnknown*, unsigned long, _GUID const&, void**)",
       "combase.dll"),
    {"module": "aswhook.dll"},
    _f("mozilla::widget::WinAudioSession::Start()", "xul.dll", "widget/windows/WinAudioSession.cpp",
       288),
    _f("mozilla::widget::WinAudioSession::Create(nsTString<char16_t>&&, nsTString<char16_t>&&, "
       "nsID&&)", "xul.dll", "widget/windows/WinAudioSession.cpp", 226),
    _f("NS_NewCancelableRunnableFunction<`lambda at .\\widget\\windows\\WinAudioSession.cpp:226:7'>"
       "(char const*, `lambda at .\\widget\\windows\\WinAudioSession.cpp:226:7'&&)::$_0::operator()",
       "xul.dll", "xpcom/threads/nsThreadUtils.h", 700),
    _f("nsThreadPool::Run()", "xul.dll", "xpcom/threads/nsThreadPool.cpp", 442),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "xul.dll", "xpcom/threads/nsThreadUtils.cpp", 471),
    _f("nsThread::ThreadFunc(void*)", "xul.dll", "xpcom/threads/nsThread.cpp", 375),
    _f("_PR_NativeRunThread(void*)", "nss3.dll"), _f("pr_root(void*)", "nss3.dll"),
    _f("thread_start<unsigned int (__stdcall*)(void *),1>", "ucrtbase.dll"),
    _f("BaseThreadInitThunk", "kernel32.dll"),
    _f("patched_BaseThreadInitThunk(int, void*, void*)", "mozglue.dll"),
    _f("__RtlUserThreadStart", "ntdll.dll"), _f("_RtlUserThreadStart", "ntdll.dll"),
]}
_WATCHDOG = {"thread_name": "Shutdown Hang Terminator", "frames": [
    _f("mozilla::(anonymous namespace)::RunWatchdog(void*)", "XUL",
       "toolkit/components/terminator/nsTerminator.cpp", 300),
    _f("_pt_root", "libnss3.dylib"), _f("_pthread_start", "libsystem_pthread.dylib"),
    _f("thread_start", "libsystem_pthread.dylib"),
]}

_SIG = "shutdownhang | mozilla::SpinEventLoopUntil<T> | nsThreadPool::ShutdownWithTimeout"
_SUGGEST_TITLE = ("suggest::store::SuggestStoreInner<T>::ingest blocks BgIOThreadPool shutdown "
                  "inside viaduct::client::Client::send_sync")
_KEY = "suggest::store::SuggestStoreInner::ingest | viaduct::client::Client::send_sync"


def _hang(threads, spin="default: nsThreadPool::ShutdownWithTimeout BgIOThreadPool", **over):
    """A processed shutdown hang: the main thread first, the watchdog last."""
    threads = [_MAIN, *threads, _WATCHDOG]
    data = {
        "report_type": "hang", "crashing_thread": 0, "signature": _SIG,
        "process_type": "parent", "release_channel": "release",
        "shutdown_progress": "xpcom-shutdown-threads",
        "moz_crash_reason": "Shutdown hanging at step XPCOMShutdownThreads. Something is "
                            "blocking the main-thread.",
        "xpcom_spin_event_loop_stack": spin,
        "json_dump": {"crash_info": {"crashing_thread": len(threads) - 1,
                                     "type": "EXC_BAD_ACCESS / KERN_INVALID_ADDRESS"},
                      "threads": threads},
    }
    data.update(over)
    return data


def _seed(raw, signature=_SIG):
    return {"uuid": "37d5021a", "signature": signature, "channel": "release",
            "product": "Firefox", "raw_crash": raw}


class TestSpinTarget(unittest.TestCase):
    def test_the_pool_the_spin_loop_names(self):
        t = hang.spin_target(_hang([]))
        self.assertEqual((t["kind"], t["name"]), ("pool", "BgIOThreadPool"))
        # Nested entries: the INNERMOST one is what the main thread is waiting for right now.
        nested = "default: nsThreadManager::Shutdown|nsThreadPool::ShutdownWithTimeout " \
                 "BackgroundThreadPool"
        t = hang.spin_target(_hang([], spin=nested))
        self.assertEqual((t["kind"], t["name"]), ("pool", "BackgroundThreadPool"))
        # A build older than bug 1976556 names no pool.
        t = hang.spin_target(_hang([], spin="default: nsThreadPool::ShutdownWithTimeout"))
        self.assertEqual((t["kind"], t["name"]), ("pool", ""))

    def test_a_single_named_thread(self):
        spin = ("default: nsThread::Shutdown: sqldb:tabnotes.sqlite #9|nsThread::Shutdown: "
                "sqldb:domain_to_categories.sqlite #7")
        t = hang.spin_target(_hang([], spin=spin))
        self.assertEqual((t["kind"], t["name"]), ("thread", "sqldb:domain_to_categories.sqlite #7"))

    def test_the_spin_loops_whose_thread_has_a_fixed_name(self):
        for entry, name in (("nsHttpConnectionMgr::Shutdown", "Socket Thread"),
                            ("ParentImpl::ShutdownBackgroundThread", "IPDL Background"),
                            ("QuotaManager::Observer::Observe profile-before-change-qm",
                             "QuotaManager IO"),
                            ("CacheFileIOManager::ShutdownEvent", "Cache2 I/O")):
            with self.subTest(entry=entry):
                t = hang.spin_target(_hang([], spin="default: " + entry))
                self.assertEqual((t["kind"], t["name"]), ("thread", name))

    def test_what_names_no_thread_is_none(self):
        # An AsyncShutdown spinner waits on JS blockers, which `async_shutdown_timeout` names.
        self.assertIsNone(hang.spin_target(
            _hang([], spin="default: AsyncShutdown Spinner for profile-before-change")))
        self.assertIsNone(hang.spin_target(_hang([], spin="")))
        self.assertIsNone(hang.spin_target({}))


class TestThreadNames(unittest.TestCase):
    def test_instances_and_the_linux_elision_match(self):
        for name, wanted in (("BgIOThreadPool #510", "BgIOThreadPool"),
                             ("BgIOThr~ool #15", "BgIOThreadPool"),
                             ("BgIOThr~Pool #2", "BgIOThreadPool"),
                             ("Backgro~Pool #2", "BackgroundThreadPool"),
                             ("StreamT~ns #247", "StreamTrans"),
                             ("sqldb:domain_to_categories.sqlite #8",
                              "sqldb:domain_to_categories.sqlite #7"),
                             ("Socket Thread", "Socket Thread")):
            with self.subTest(name=name):
                self.assertTrue(hang.thread_matches(name, wanted))

    def test_a_bare_prefix_does_not(self):
        # `Backgro` is also how Linux starts `BackgroundFileSaver`'s name.
        self.assertFalse(hang.thread_matches("Backgro~aver #1", "BackgroundThreadPool"))
        self.assertFalse(hang.thread_matches("Background", "BackgroundThreadPool"))
        self.assertFalse(hang.thread_matches("BgIOThreadPool #1", "BackgroundThreadPool"))
        self.assertFalse(hang.thread_matches("", "BgIOThreadPool"))


class TestAwaitedWork(unittest.TestCase):
    def test_the_busy_pool_thread_its_bucket_and_its_title(self):
        s = hang.awaited_summary(_hang([_IDLE_POOL, _SUGGEST]))
        self.assertEqual((s["kind"], s["name"], s["threads"], s["busy"], s["idle"]),
                         ("pool", "BgIOThreadPool", 2, 1, 1))
        self.assertEqual((s["thread"]["index"], s["thread"]["name"]), (2, "BgIOThreadPool #510"))
        # The KEY is the two ends of the work, with generics dropped: the same on macOS
        # (37d5021a), Linux (e794dacd, 6b31256d) and Windows (ca4f5fe5), where a first-three-
        # frames key read three cohorts (inlining moves the middle; Linux spells Rust methods
        # `<Type>::method`; Windows adds the method's generics).
        self.assertEqual(s["bucket"], _KEY)
        # The shape Jens gave 2071528 and 2073426: the work, the pool, the blocking call. The
        # uniffi scaffolding under `ingest` is glue and does not name the work.
        self.assertEqual(s["title"], _SUGGEST_TITLE)
        # The WORK frames' files only -- no message loop, no thread start.
        self.assertIn(_AS + "viaduct/src/client.rs", s["files"])
        self.assertIn(_AS + "suggest/src/store.rs", s["files"])
        self.assertNotIn("ipc/chromium/src/base/message_loop.cc", s["files"])
        self.assertNotIn("xpcom/threads/nsThreadPool.cpp", s["files"])
        self.assertEqual(s["other_busy"], [])
        self.assertLessEqual(len(s["thread"]["frames"]), hang.MAX_FRAMES)

    def test_idle_is_no_work_frame_so_a_mutex_wait_is_busy(self):
        self.assertTrue(hang.is_idle(_IDLE_POOL["frames"]))
        self.assertTrue(hang.is_idle(_SOCKET_IDLE["frames"]))
        self.assertFalse(hang.is_idle(_SUGGEST["frames"]))
        self.assertFalse(hang.is_idle(_CUPS_MUTEX["frames"]))
        self.assertEqual(hang.bucket_key(_CUPS_MUTEX["frames"]),
                         "nsPrinterCUPS::SupportsColor | nsPrinterCUPS::IsCUPSVersionAtLeast")

    def test_busy_before_idle_and_the_other_busy_threads_are_listed(self):
        s = hang.awaited_summary(_hang([_IDLE_POOL, _CUPS_MUTEX, _SUGGEST]))
        self.assertEqual(s["thread"]["name"], "BgIOThreadPool #510")
        self.assertEqual([o["name"] for o in s["other_busy"]], ["BgIOThr~Pool #4"])
        self.assertEqual((s["busy"], s["idle"]), (2, 1))

    def test_all_idle_says_so_and_names_nothing(self):
        s = hang.awaited_summary(_hang([_IDLE_POOL]))
        self.assertEqual((s["threads"], s["busy"], s["idle"]), (1, 0, 1))
        self.assertNotIn("thread", s)
        self.assertNotIn("title", s)
        s = hang.awaited_summary(_hang([_SOCKET_IDLE], spin="default: nsHttpConnectionMgr::Shutdown"))
        self.assertEqual((s["kind"], s["name"], s["busy"]), ("thread", "Socket Thread", 0))

    def test_an_unnamed_pool_takes_every_pool_worker(self):
        s = hang.awaited_summary(_hang([_IDLE_POOL, _SUGGEST, _SOCKET_IDLE],
                                       spin="default: nsThreadPool::ShutdownWithTimeout"))
        self.assertEqual(s["threads"], 2, "the socket thread is not a pool worker")
        self.assertEqual(s["thread"]["name"], "BgIOThreadPool #510")

    def test_no_thread_of_that_name(self):
        s = hang.awaited_summary(_hang([_SUGGEST], spin="default: nsThreadPool::"
                                                        "ShutdownWithTimeout StreamTrans"))
        self.assertEqual((s["threads"], s["busy"]), (0, 0))
        self.assertIsNone(hang.awaited_summary(_hang([_SUGGEST], spin="")))

    def test_symbols_are_cleaned_the_way_socorro_does(self):
        self.assertEqual(hang.clean_symbol("suggest::store::SuggestStoreInner<suggest::rs::"
                                           "Client>::ingest<suggest::rs::Client>(suggest::Q)"),
                         "suggest::store::SuggestStoreInner<T>::ingest<T>")
        self.assertEqual(hang.clean_symbol("thread_start<unsigned int (__cdecl*)(void *),1>"),
                         "thread_start<T>")
        self.assertEqual(hang.clean_symbol(""), "")

    def test_windows_thread_start_and_runnable_frames_are_plumbing(self):
        # 7d923464 (bug 2071528's report): `_RtlUserThreadStart` / `__RtlUserThreadStart` under
        # the thread start and the `NS_NewCancelableRunnableFunction` wrapper above the work
        # read as work frames, so the bucket keyed on `_RtlUserThreadStart`.
        s = hang.awaited_summary(_hang(
            [_AUDIO], spin="default: nsThreadPool::ShutdownWithTimeout BackgroundThreadPool"))
        self.assertEqual(s["bucket"], "mozilla::widget::WinAudioSession::Create | "
                                      "LRPC_CASSOCIATION::AlpcConnect")
        self.assertEqual(s["title"], "mozilla::widget::WinAudioSession::Create blocks "
                                     "BackgroundThreadPool shutdown inside "
                                     "LRPC_CASSOCIATION::AlpcConnect")
        # The AV hook between CoCreateInstance and Start is kept as work (it is informative)
        # but sits in the middle, where a key must not look.
        self.assertIn("aswhook.dll", [f["module"] for f in hang.work_frames(_AUDIO["frames"])])

    def test_work_ends_at_the_outermost_run_loop(self):
        frames = [
            _f("Spooler::SendRequest()", "rpcrt4.dll"),
            _f("NS_ProcessNextEvent(nsIThread*, bool)"),
            _f("mozilla::SpawnPrintBackgroundTask<Printer>::<lambda_1>::operator()()"),
            _f("nsThreadPool::Run()"),
            _f("<unknown in ucrtbase.dll>", "ucrtbase.dll"),
            _f("RtlUserThreadStart", "ntdll.dll"),
        ]
        summary = hang.awaited_summary(_hang([{"thread_name": "BgIOThreadPool #39",
                                              "frames": frames}]))
        self.assertEqual(summary["bucket"], "mozilla::SpawnPrintBackgroundTask | "
                                            "Spooler::SendRequest")
        self.assertEqual(summary["title"], "mozilla::SpawnPrintBackgroundTask<T> blocks "
                                           "BgIOThreadPool shutdown inside Spooler::SendRequest")
        self.assertTrue(hang.is_idle(frames[3:]))

    def test_unknown_functions_use_the_module_label(self):
        frames = [_f("<unknown in ntdll.dll>", "ntdll.dll"),
                  _f("<unknown in rpcrt4.dll>", "rpcrt4.dll")]
        self.assertEqual(hang.work_and_call(frames), ("rpcrt4.dll", "rpcrt4.dll"))

    def test_old_lambda_key_spellings_are_aliases(self):
        key = "RunTask | WaitForResult"
        old = "RunTask::::operator | WaitForResult"
        aliases = {key, old, "RunTask | WaitForResult::::operator",
                   "RunTask::::operator | WaitForResult::::operator"}
        self.assertEqual(hang.bucket_aliases(key), aliases)
        self.assertEqual(hang.bucket_aliases(old), aliases)

    def test_old_lambda_key_when_both_ends_normalize_to_the_same_function(self):
        frames = [_f("RunTask()"), _f("RunTask::<lambda_1>::operator()()")]
        self.assertIn("RunTask::::operator | RunTask", hang.bucket_aliases(hang.bucket_key(frames)))

    def test_a_plt_stub_is_skipped(self):
        # `<.plt ELF section in libxul.so>` cleaned to `<T>` like `<unknown in X>` did.
        plt = _f("<.plt ELF section in libxul.so>", "libxul.so")
        self.assertTrue(hang.is_transparent(plt))
        frames = [_f("__libc_poll", "libc.so.6"), plt,
                  _f("nsFoo::Poll()", "libxul.so", "xpcom/Foo.cpp", 3)]
        self.assertEqual(hang.work_and_call(frames), ("nsFoo::Poll", "nsFoo::Poll"))

    def test_the_work_symbols_come_from_the_whole_stack(self):
        # Pad the Suggest stack so its work lies past the printed frames.
        pad = [_f("PR_Read", "libnss3.dylib")] * hang.MAX_FRAMES
        deep = dict(_SUGGEST, frames=pad + _SUGGEST["frames"])
        s = hang.awaited_summary(_hang([deep]))
        printed = {f["function"] for f in s["thread"]["frames"]}
        self.assertFalse(any("ingest" in f for f in printed))
        self.assertIn("suggest::store::SuggestStoreInner::ingest", s["work_symbols"])
        self.assertNotIn("nsThreadPool::Run", s["work_symbols"])

    def test_the_socket_threads_poll_is_still_a_common_state(self):
        # The shipped table spelled the thunk `{virtual override thunk`; it names the method now.
        frames = [_f(f, "libxul.so") for f in (
            "PR_Poll", "mozilla::net::nsSocketTransportService::Run()",
            "{virtual override thunk({offset(-32)}, mozilla::net::nsSocketTransportService::"
            "Run())}", "nsThread::ProcessNextEvent(bool, bool*)",
            "mozilla::ipc::MessagePumpForNonMainThreads::Run(base::MessagePump::Delegate*)",
            "MessageLoop::Run()")]
        self.assertIn(hang.state_key(frames), hang.common_states())

    def test_lambda_spellings_share_the_enclosing_function(self):
        enclosing = "nsWindow::Update<Mode>"
        self.assertEqual(hang.clean_symbol(enclosing + "::<lambda_1>::operator()::"
                                           "<lambda_2>::operator()()"), "nsWindow::Update<T>")
        self.assertEqual(hang.clean_symbol(enclosing + "(Mode)::$_0::operator()()"),
                         "nsWindow::Update<T>")

    def test_adjustor_thunks_use_the_target_method(self):
        method = "nsAStreamCopier::Run()"
        wrapped = "{virtual override thunk({offset(-16)}, " + method + ")}"
        self.assertEqual(hang.clean_symbol(wrapped), "nsAStreamCopier::Run")
        self.assertEqual(hang.clean_symbol("non-virtual thunk to " + method),
                         "nsAStreamCopier::Run")

    def test_a_rust_impl_block_is_the_types_path(self):
        # Linux symbolises a Rust method through its impl block; macOS and Windows do not. The
        # same cohort must clean, key and wait-match the same way on all three (6b31256d).
        self.assertEqual(hang.clean_symbol("<viaduct::client::Client>::send_sync"),
                         "viaduct::client::Client::send_sync")
        self.assertEqual(hang.clean_symbol("<remote_settings::client::ViaductApiClient as "
                                           "remote_settings::client::ApiClient>::fetch_changeset"),
                         "remote_settings::client::ViaductApiClient::fetch_changeset")
        self.assertEqual(hang.clean_symbol("<suggest::store::SuggestStoreInner<suggest::rs::"
                                           "SuggestRemoteSettingsClient>>::ingest"),
                         "suggest::store::SuggestStoreInner<T>::ingest")
        self.assertTrue(hang.is_wait({"function": "<std::sys::sync::condvar::futex::Condvar>"
                                                  "::wait"}))
        self.assertTrue(hang.is_wait({"function": "<pollster::Signal>::wait"}))
        # The key drops generics altogether: Windows' `ingest<T>` and macOS' `ingest` are one.
        self.assertEqual(hang.identity("suggest::store::SuggestStoreInner<S>::ingest<S>(x)"),
                         "suggest::store::SuggestStoreInner::ingest")
        # An impl block with no path inside is still read as one; nothing real spells this.
        self.assertEqual(hang.clean_symbol("<T>::x"), "T::x")

    def test_frames_text_is_socorros_layout_with_long_functions_cut(self):
        text = hang.frames_text(hang.normalize_frames(_SUGGEST["frames"]), 3)
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], "0  libsystem_kernel.dylib  __psynch_cvwait")
        self.assertIn("third_party/rust/pollster/src/lib.rs:69", lines[2])
        long = hang.frames_text(hang.normalize_frames(_SUGGEST["frames"]), 14).split("\n")[12]
        self.assertIn("...", long)
        self.assertLess(len(long), 260)


_ROW = {"node": "9583cc38e7cb2a4b1c0d", "author": "Drew Willcoxon <adw@mozilla.com>",
        "desc": "Bug 1952588 - Vendor application-services to 138 for Suggest geo expansion. "
                "r=bdk,daisuke\n\nThis vendors the desktop-138 branch", "lineno": 636}
_ORIGIN = {"node": "9583cc38e7cb", "bug": 1952588, "author": "Drew Willcoxon <adw@mozilla.com>",
           "author_email": "adw@mozilla.com", "path": _AS + "suggest/src/store.rs", "line": 636,
           "function": "suggest::store::SuggestStoreInner<T>::ingest", "stackpos": 9,
           "desc": "Bug 1952588 - Vendor application-services to 138 for Suggest geo expansion. "
                   "r=bdk,daisuke"}


class TestTheAwaitedOrigin(unittest.TestCase):
    """Who last changed the awaited work: the blame of its frame, which is what an actionable
    verdict on a hang is routed by (bug 2073349's verification run took the WAIT code's blame)."""

    def test_the_frames_to_blame_are_the_work_outermost_first_and_ours(self):
        cands = hang.work_frame_candidates(_SUGGEST["frames"])
        self.assertEqual([hang.clean_symbol(f["function"]) for f in cands],
                         ["suggest::store::SuggestStoreInner<T>::ingest",
                          "remote_settings::RemoteSettingsClient::sync",
                          "remote_settings::client::RemoteSettingsClient<T>::sync"])
        # A frame with no source file (a system library) or in a vendored crate is nobody's.
        frames = [_f("pollster::Signal::wait", "XUL", "third_party/rust/pollster/src/lib.rs", 69),
                  _f("CoCreateInstance", "combase.dll"),
                  _f("mozilla::widget::WinAudioSession::Start()", "xul.dll",
                     "widget/windows/WinAudioSession.cpp", 288)]
        self.assertEqual([f["function"] for f in hang.work_frame_candidates(frames)],
                         ["mozilla::widget::WinAudioSession::Start()"])
        self.assertEqual(hang.work_frame_candidates(_IDLE_POOL["frames"]), [])

    def test_a_blame_row_becomes_the_origin_record(self):
        frame = _SUGGEST["frames"][9]
        self.assertEqual(hang.origin_from_row(_ROW, frame, stackpos=9), _ORIGIN)
        bare = hang.origin_from_row({"node": "abc", "author": "someone", "desc": ""}, frame)
        self.assertEqual((bare["bug"], bare["author_email"], bare["desc"]), (None, "", ""))

    def test_the_origin_is_the_work_frames_blame_with_the_next_frame_as_fallback(self):
        calls = []

        def fake_annotate(path, channel, node, line):
            calls.append((path, channel, node, line))
            if path.endswith("store.rs"):
                return None            # hg had no row for the first frame
            return dict(_ROW, node="deadbeef0000cafe", lineno=line)

        with mock.patch.object(hang, "_annotate_line", side_effect=fake_annotate):
            origin = hang.awaited_origin(_hang([_IDLE_POOL, _SUGGEST]), "release")
        self.assertEqual(calls[0][:3], (_AS + "suggest/src/store.rs", "release", "36f485dbc605"))
        self.assertEqual(calls[1][0], _AS + "remote_settings/src/lib.rs")
        self.assertEqual((origin["node"], origin["path"], origin["stackpos"]),
                         ("deadbeef0000", _AS + "remote_settings/src/lib.rs", 8))
        # The revision comes from the frame's own URI, never from tip.
        self.assertTrue(all(c[2] == "36f485dbc605" for c in calls))

    def test_no_busy_thread_or_no_blame_is_no_origin(self):
        with mock.patch.object(hang, "_annotate_line", return_value=None) as ann:
            self.assertIsNone(hang.awaited_origin(_hang([_IDLE_POOL]), "release"))
            ann.assert_not_called()
            self.assertIsNone(hang.awaited_origin(_hang([_SUGGEST]), "release"))
            self.assertEqual(ann.call_count, 3, "three frames tried, then give up")
        self.assertIsNone(hang.awaited_origin(_hang([_SUGGEST], spin=""), "release"))


def _t(frame, trust):
    return dict(frame, trust=trust)


# Synthetic libsecret stack with repeated scans and one intervening CFI frame.
_LIBSECRET = {"thread_name": "BgIOThr~Pool #3", "frames": [
    _t(_f("__syscall_cancel_arch", "libc.so.6"), "context"),
    _t(_f("__internal_syscall_cancel", "libc.so.6"), "cfi"),
    _t(_f("__GI_ppoll", "libc.so.6"), "cfi"),
    _t(_f("g_main_context_iterate_unlocked", "libglib-2.0.so.0"), "cfi"),
    _t(_f("g_main_loop_run", "libglib-2.0.so.0"), "cfi"),
    _t({"module": "libsecret-1.so.0"}, "cfi"),
    _t({"module": "libsecret-1.so.0"}, "scan"),
    _t(_f("free", "firefox-bin"), "scan"),
    _t(_f("LibSecret::StoreSecret(nsTSubstring<char> const&)", "libxul.so",
          "security/manager/ssl/LibSecret.cpp", 187), "scan"),
    _t(_f("mozilla::detail::MutexImpl::unlock()", "firefox-bin", "mozglue/misc/Mutex_posix.cpp",
          100), "cfi"),
    _t(_f("realloc", "firefox-bin", "memory/build/malloc_decls.h", 53), "scan"),
    _t(_f("nsThreadPool::Run()", "libxul.so", "xpcom/threads/nsThreadPool.cpp", 442), "scan"),
    _t(_f("_dl_catch_error", "ld-linux-x86-64.so.2", "elf/dl-catch.c", 20), "scan"),
]}
# Synthetic QuotaManager stack with one scan followed by CFI frames.
_SQLITE = {"thread_name": "QuotaManager IO", "frames": [
    _t(_f("fsync", "libc.so.6"), "context"),
    _t(_f("unixSync", "libxul.so", "third_party/sqlite3/src/sqlite3.c", 41000), "scan"),
    _t(_f("syncJournal", "libxul.so", "third_party/sqlite3/src/sqlite3.c", 58000), "cfi"),
    _t(_f("mozilla::storage::Statement::Execute()", "libxul.so",
          "storage/mozStorageStatement.cpp", 600), "cfi"),
    _t(_f("mozilla::dom::quota::QuotaManager::UnloadQuota()", "libxul.so",
          "dom/quota/ActorsParent.cpp", 4000), "cfi"),
    _t(_f("nsThread::ThreadFunc(void*)", "libxul.so", "xpcom/threads/nsThread.cpp", 375), "cfi"),
    _t(_f("start_thread", "libc.so.6"), "cfi"),
]}


class TestScannedFrames(unittest.TestCase):
    def test_reliable_frames(self):
        def keep(trusts):
            frames = [{"function": "F{}".format(i), "trust": t} for i, t in enumerate(trusts)]
            return [int(f["function"][1:]) for f in hang.reliable(frames)]
        self.assertEqual(keep(["context", "scan", "cfi", "cfi"]), [0, 1, 2, 3])
        # One non-scanned frame suffices at stack end; a final scan is dropped.
        self.assertEqual(keep(["context", "scan", "cfi"]), [0, 1, 2])
        self.assertEqual(keep(["context", "cfi", "scan"]), [0, 1])
        # Drop the scans and intervening frame until frame 5 passes the lookahead check.
        self.assertEqual(keep(["context", "cfi", "scan", "scan", "cfi", "scan", "cfi", "cfi",
                               "frame_pointer"]), [0, 1, 5, 6, 7, 8])
        frames = [{"function": "A"}, "junk", {"function": "B", "trust": "frame_pointer"}]
        self.assertEqual(hang.reliable(frames), [frames[0], frames[2]])
        self.assertEqual(hang.reliable(None), [])

    def test_a_lost_walk_names_neither_the_bucket_nor_the_blame(self):
        raw = _hang([_IDLE_POOL, _LIBSECRET])
        s = hang.awaited_summary(raw)
        self.assertEqual(s["thread"]["name"], "BgIOThr~Pool #3")
        self.assertEqual(s["bucket"], "libsecret-1.so.0")
        self.assertEqual(s["title"], "libsecret-1.so.0 blocks BgIOThreadPool shutdown")
        self.assertEqual(s["files"], [])
        # Keep scanned frames in the displayed stack, and say which are unreliable.
        self.assertEqual(s["thread"]["frames"][7]["function"], "free")
        self.assertEqual(s["thread"]["unreliable"], [6, 7, 8, 9, 10, 11, 12])
        block = report_bug.build_awaited_work_block({"hang_awaited_work": s})
        self.assertTrue(block.endswith(
            "```\nFrames 6-11 are unreliable: the stack walker fell back to scanning the stack "
            "there, so they may not be real calls."))
        self.assertEqual(hang.work_frame_candidates(hang.reliable(_LIBSECRET["frames"])), [])
        with mock.patch.object(hang, "_annotate_line") as ann:
            self.assertIsNone(hang.awaited_origin(raw, "nightly"))
        ann.assert_not_called()

    def test_a_confirmed_scan_keeps_the_stack(self):
        raw = _hang([_SQLITE], spin="default: QuotaManager::Observer::Observe")
        s = hang.awaited_summary(raw)
        self.assertEqual(s["bucket"], "mozilla::dom::quota::QuotaManager::UnloadQuota | unixSync")
        untrusted = [{k: v for k, v in f.items() if k != "trust"} for f in _SQLITE["frames"]]
        self.assertEqual(hang.bucket_key(untrusted), s["bucket"])
        self.assertNotIn("unreliable", s["thread"])
        self.assertTrue(report_bug.build_awaited_work_block({"hang_awaited_work": s})
                        .endswith("```"))
        with mock.patch.object(hang, "_annotate_line", return_value=dict(_ROW, lineno=4000)):
            origin = hang.awaited_origin(raw, "nightly")
        self.assertEqual((origin["function"], origin["stackpos"]),
                         ("mozilla::dom::quota::QuotaManager::UnloadQuota", 4))

    def test_the_note_names_printed_frames_only(self):
        rows = [{"stackpos": i, "function": "F{}".format(i)} for i in range(6)]
        note = report_bug._unreliable_note({"frames": rows, "unreliable": [1, 3, 4, 5, 9]}, 6)
        self.assertEqual(note, "\nFrames 1, 3-5 are unreliable: the stack walker fell back to "
                               "scanning the stack there, so they may not be real calls.")
        self.assertIn("Frame 3 is unreliable", report_bug._unreliable_note(
            {"frames": rows, "unreliable": [3]}, 6))
        self.assertEqual(report_bug._unreliable_note({"frames": rows, "unreliable": [9]}, 6), "")
        self.assertEqual(report_bug._unreliable_note({"frames": rows}, 6), "")
        exited = {"exited_thread": {"index": 4, "name": "Pool #1", "frames": rows[:2],
                                    "unreliable": [1]}}
        self.assertTrue(report_bug._main_subject_block(exited, 12).endswith(
            "Frame 1 is unreliable: the stack walker fell back to scanning the stack there, so "
            "it may not be a real call."))

    def test_a_thread_whose_work_is_only_scanned_is_idle_in_the_census(self):
        lost = {"thread_name": "WRScene~derLP#0", "frames": [
            _t(_f("__GI___poll", "libc.so.6"), "context"),
            _t(_f("mozilla::Foo::Bar()", "libxul.so"), "scan"),
            _t(_f("realloc", "firefox-bin"), "scan")]}
        census = hang.census(_hang([_SUGGEST, lost]))
        self.assertIn((2, "WRScene~derLP#0"), census["idle"])
        self.assertEqual([r["index"] for r in census["rows"]], [1])


class TestThePromptFact(unittest.TestCase):
    def test_the_awaited_thread_reaches_the_crash_facts(self):
        facts = "\n".join(triage._crash_facts({"raw_crash": _hang([_IDLE_POOL, _SUGGEST])}))
        self.assertIn("AWAITED WORK", facts)
        self.assertIn("Thread 2 `BgIOThreadPool #510`, 1 idle:", facts)
        self.assertIn("viaduct::client::Client::send_sync", facts)
        self.assertIn("suggest::store::SuggestStoreInner<S>::ingest", facts)
        self.assertIn("Bucket (the work | the blocking call): " + _KEY, facts)
        # The direction, stated once: the wait is the symptom, the awaited work the finding.
        self.assertIn("the wait in the analysed stack is the symptom", facts)
        self.assertIn("`<work> blocks BgIOThreadPool shutdown inside <call>`", facts)

    def test_the_origin_reaches_the_prompt_as_the_candidate(self):
        crash = {"raw_crash": _hang([_IDLE_POOL, _SUGGEST]), "hang_awaited_origin": _ORIGIN}
        facts = "\n".join(triage._crash_facts(crash))
        self.assertIn("Last changed by (blame of frame 9 `suggest::store::SuggestStoreInner<T>::"
                      "ingest`, " + _AS + "suggest/src/store.rs:636): changeset 9583cc38e7cb "
                      "(bug 1952588) by Drew Willcoxon <adw@mozilla.com>. THIS is the `candidate`",
                      facts)
        self.assertIn("START `mechanism.statement` with what this thread does", facts)
        self.assertIn("do NOT restate how the wait works", facts)
        # No origin, no line -- and the fact still stands.
        facts = "\n".join(triage._crash_facts({"raw_crash": _hang([_IDLE_POOL, _SUGGEST])}))
        self.assertIn("AWAITED WORK", facts)
        self.assertNotIn("Last changed by", facts)

    def test_all_idle_is_said_in_the_kinds_own_words(self):
        lines = "\n".join(triage._awaited_work_lines(_hang([_IDLE_POOL])))
        self.assertIn("1 thread in this dump, all idle in the pool's own wait", lines)
        self.assertIn("do NOT name a subsystem for it", lines)
        lines = "\n".join(triage._awaited_work_lines(
            _hang([_SOCKET_IDLE], spin="default: nsHttpConnectionMgr::Shutdown")))
        self.assertIn("waiting for Socket Thread (1 thread in this dump, idle in its own event "
                      "loop", lines)
        lines = "\n".join(triage._awaited_work_lines(
            _hang([_SUGGEST], spin="default: nsThreadPool::ShutdownWithTimeout StreamTrans")))
        self.assertIn("no thread of that name is in this dump", lines)

    def test_nothing_on_a_fault_or_an_unnamed_wait(self):
        self.assertEqual(triage._awaited_work_lines({}), [])
        self.assertEqual(triage._awaited_work_lines(
            _hang([_SUGGEST], spin="default: AsyncShutdown Spinner for quit-application")), [])
        facts = "\n".join(triage._crash_facts({"raw_crash": {"reason": "SIGSEGV"}}))
        self.assertNotIn("AWAITED WORK", facts)

    def test_an_ordinary_fault_inside_a_spin_loop_is_not_called_a_shutdown_hang(self):
        # The annotation describes nested event loops on ordinary crashes too. A recognised
        # shutdown-shaped entry is not enough to redirect analysis away from the faulting stack.
        raw = _hang([_SUGGEST], report_type="crash", signature="mozilla::Foo::Bar",
                    moz_crash_reason="MOZ_CRASH(oops)")
        facts = "\n".join(triage._crash_facts(
            {"signature": "mozilla::Foo::Bar", "raw_crash": raw}))
        self.assertNotIn("WATCHDOG / TIMEOUT CRASH", facts)
        self.assertNotIn("AWAITED WORK", facts)


def _actionable(paths, title="", decision=Decision.actionable, lines=None):
    cits = [RefCitation(filename=p, line=(lines or {}).get(p, 1)) for p in paths]
    return Dossier(
        candidate=Candidate(node="5017c221a10c", bug=1747526, author="Nika Layzell"),
        verdict=Verdict(decision=decision, confidence=Confidence.probable, title=title,
                        mechanism=Claim(statement="the wait has no timer", citations=cits),
                        consistency=Claim(statement="flat rate", citations=cits),
                        needinfo_draft=None if decision == Decision.actionable else "please look"),
    )


class TestTheOrchestrator(unittest.TestCase):
    def test_the_awaited_work_is_recorded_on_a_hang_and_only_there(self):
        d = _actionable(["xpcom/threads/nsThreadPool.cpp"])
        orch._record_hang_awaited_work(d, _seed(_hang([_IDLE_POOL, _SUGGEST])))
        work = d.corroborations["hang_awaited_work"]
        self.assertEqual((work["thread"]["name"], work["title"]),
                         ("BgIOThreadPool #510", _SUGGEST_TITLE))
        d = _actionable(["xpcom/threads/nsThreadPool.cpp"])
        raw = dict(_hang([_SUGGEST]), report_type="crash", moz_crash_reason=None)
        orch._record_hang_awaited_work(d, _seed(raw, signature="mozilla::Foo::Bar"))
        self.assertNotIn("hang_awaited_work", d.corroborations)
        d = _actionable(["xpcom/threads/nsThreadPool.cpp"])
        orch._record_hang_awaited_work(d, _seed(_hang([_SUGGEST], spin="")))
        self.assertNotIn("hang_awaited_work", d.corroborations)

    def _gated(self, paths, threads=(_IDLE_POOL, _SUGGEST), decision=Decision.actionable):
        d = _actionable(paths, title="kept", decision=decision)
        seed = _seed(_hang(list(threads)))
        orch._record_hang_awaited_work(d, seed)
        orch._apply_hang_wait_gate(d, seed)
        return d

    def test_a_mechanism_that_is_the_wait_is_not_actionable(self):
        # Bug 2073349's citations: nsThreadManager.cpp:214 and nsThreadPool.cpp:533/588/615.
        d = self._gated(["xpcom/threads/nsThreadManager.cpp", "xpcom/threads/nsThreadPool.cpp"])
        v = d.verdict
        self.assertEqual((v.decision, v.abstain_kind), (Decision.abstain, AbstainKind.pre_existing))
        self.assertIn("explains the main thread's wait", v.abstain_reason)
        self.assertIn("thread 2 `BgIOThreadPool #510`", v.abstain_reason)
        self.assertEqual(d.corroborations["hang_wait_not_actionable"],
                         ["xpcom/threads/nsThreadManager.cpp", "xpcom/threads/nsThreadPool.cpp"])
        # The mechanism and the title stay on the page; only the filing is gone.
        self.assertEqual(v.mechanism.statement, "the wait has no timer")
        self.assertEqual(v.title, "kept")

    def test_the_wait_code_off_the_stack_counts_as_the_wait_too(self):
        # `SpinEventLoopUntil.h` is inlined into the main thread's frames and never a frame file.
        d = self._gated(["xpcom/threads/SpinEventLoopUntil.h"])
        self.assertEqual(d.verdict.decision, Decision.abstain)

    def test_a_mechanism_on_the_awaited_thread_stands(self):
        d = self._gated(["xpcom/threads/nsThreadManager.cpp", _AS + "viaduct/src/client.rs"])
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertNotIn("hang_wait_not_actionable", d.corroborations)

    def test_a_mechanism_through_code_off_both_stacks_stands(self):
        # Jens's 2073426: the viaduct necko backend's timer and the Suggest blocker, neither on
        # thread 25, plus the wait. Not a wait-code-only set, so untouched.
        d = self._gated(["xpcom/threads/nsThreadManager.cpp",
                         "services/application-services/components/viaduct-necko/backend.cpp"])
        self.assertEqual(d.verdict.decision, Decision.actionable)

    def test_it_fires_when_the_awaited_threads_are_all_idle(self):
        # The catch-all with nothing visible behind it is still the catch-all.
        d = self._gated(["xpcom/threads/nsThreadPool.cpp"], threads=(_IDLE_POOL,))
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertIn("not visible in this dump", d.verdict.abstain_reason)

    def test_only_actionable_and_only_with_a_cited_mechanism(self):
        d = self._gated(["xpcom/threads/nsThreadPool.cpp"], decision=Decision.lead)
        self.assertEqual(d.verdict.decision, Decision.lead)
        # A cited mechanism whose citations name no source path (a struct layout) leaves the
        # gate nothing to compare, so it stands.
        d = _actionable(["xpcom/threads/nsThreadPool.cpp"], title="t")
        d.verdict = d.verdict.model_copy(update={"mechanism": Claim(
            statement="the wait has no timer",
            citations=[{"kind": "struct_layout", "type_name": "nsThreadPool", "offset": 8}])})
        seed = _seed(_hang([_SUGGEST]))
        orch._record_hang_awaited_work(d, seed)
        orch._apply_hang_wait_gate(d, seed)
        self.assertEqual(d.verdict.decision, Decision.actionable)
        # No spin target recorded: the machinery prefixes alone decide (2026-09-21 -- bug
        # 2074041's `AsyncShutdown Spinner` named no thread, this gate had nothing to read, and
        # an `ipc/glue`-only mechanism was filed). Wait code only -> abstain; anything off the
        # machinery -> stands.
        d = _actionable(["xpcom/threads/nsThreadPool.cpp"])
        orch._apply_hang_wait_gate(d, _seed(_hang([_SUGGEST], spin="")))
        self.assertEqual(d.verdict.decision, Decision.abstain)
        d = _actionable(["xpcom/threads/nsThreadPool.cpp", _AS + "viaduct/src/client.rs"])
        orch._apply_hang_wait_gate(d, _seed(_hang([_SUGGEST], spin="")))
        self.assertEqual(d.verdict.decision, Decision.actionable)

    def test_citation_paths_come_from_filenames_and_searchfox_links(self):
        claim = Claim(statement="s", citations=[
            RefCitation(filename="/xpcom/threads/nsThreadPool.cpp", line=615),
            {"kind": "searchfox", "permalink": "https://searchfox.org/firefox-release/rev/36f4/"
                                               "xpcom/threads/nsThreadManager.cpp#210-216",
             "symbol_id": "x", "repo": "mozilla-release"},
            {"kind": "searchfox", "permalink": "https://searchfox.org/firefox-release/source/"
                                               "storage/mozStorageConnection.cpp#973-990",
             "symbol_id": "y", "repo": "mozilla-release"},
        ])
        self.assertEqual(orch._citation_paths(claim),
                         {"xpcom/threads/nsThreadPool.cpp", "xpcom/threads/nsThreadManager.cpp",
                          "storage/mozStorageConnection.cpp"})
        self.assertEqual(orch._citation_paths(None), set())

    def test_the_gates_run_it(self):
        import inspect

        src = inspect.getsource(orch.apply_deterministic_gates)
        record = "_record_hang_awaited_work(result.dossier, seed)"
        origin = "_apply_hang_origin_gate(result.dossier, seed)"
        age = "_apply_signature_age_gate(result.dossier, seed)"
        gate = "_apply_hang_wait_gate(result.dossier, seed)"
        title = "_ensure_actionable_title(result.dossier)"
        for call in (record, origin, age, gate, title):
            self.assertIn(call, src)
        self.assertLess(src.index(record), src.index(origin))
        self.assertLess(src.index(origin), src.index(age))
        self.assertLess(src.index(age), src.index(gate))
        self.assertLess(src.index(gate), src.index(title))

        # Production has online candidate-specific resolvers before the shared gate ladder.
        # Route first so they inspect the awaited-work candidate, not the discarded model pick.
        # Both passes settle through `_settle` (the first, and a confirming one).
        self.assertIn("_settle(result, seed)", inspect.getsource(orch.run_evidence_agent))
        self.assertIn("_settle(confirmed, seed)",
                      inspect.getsource(orch._confirm_before_publishing))
        worker = inspect.getsource(orch._settle)
        worker_origin = "_apply_hang_origin_gate(result.dossier, seed)"
        backout = "_resolve_candidate_backout(result.dossier, seed)"
        compiled = "_resolve_compiled_out(result.dossier, seed)"
        shared = "apply_deterministic_gates("
        self.assertLess(worker.index(worker_origin), worker.index(backout))
        self.assertLess(worker.index(worker_origin), worker.index(compiled))
        self.assertLess(worker.index(compiled), worker.index(shared))

    def _routed(self, decision=Decision.actionable, origin=_ORIGIN, threads=(_IDLE_POOL, _SUGGEST),
                title=""):
        d = _actionable([_AS + "viaduct/src/client.rs"], title=title, decision=decision)
        seed = dict(_seed(_hang(list(threads))), hang_awaited_origin=origin)
        orch._record_hang_awaited_work(d, seed)
        orch._apply_hang_origin_gate(d, seed)
        return d, seed

    def test_an_actionable_hang_is_routed_by_the_awaited_works_blame(self):
        d, _ = self._routed()
        c = d.candidate
        self.assertEqual((c.node, c.bug, c.author, c.author_email, c.channel),
                         ("9583cc38e7cb", 1952588, "Drew Willcoxon <adw@mozilla.com>",
                          "adw@mozilla.com", "release"))
        self.assertEqual(d.corroborations["hang_awaited_origin"]["function"],
                         "suggest::store::SuggestStoreInner<T>::ingest")
        # The model's pick is kept, so the disagreement is measurable.
        self.assertEqual(d.corroborations["hang_model_origin"], "5017c221a10c")
        # ...and the empty title is the awaited work's.
        self.assertEqual(d.verdict.title, _SUGGEST_TITLE)

    def test_the_models_own_title_and_a_matching_pick_are_kept(self):
        d, _ = self._routed(title="Suggest ingest blocks the pool",
                            origin=dict(_ORIGIN, node="5017c221a10c"))
        self.assertEqual(d.verdict.title, "Suggest ingest blocks the pool")
        self.assertNotIn("hang_model_origin", d.corroborations)

    def test_routing_twice_preserves_online_candidate_safety_facts(self):
        d, seed = self._routed()
        d.candidate = d.candidate.model_copy(update={
            "backedout_by": "backedout0001", "is_backout": True,
            "backout_of_same_push": "reverted00001", "git_commit": "git000000001",
        })

        # `run_evidence_agent` routes, enriches online, then the shared ladder routes again.
        orch._apply_hang_origin_gate(d, seed)

        self.assertEqual(d.candidate.node, _ORIGIN["node"])
        self.assertEqual(d.candidate.backedout_by, "backedout0001")
        self.assertTrue(d.candidate.is_backout)
        self.assertEqual(d.candidate.backout_of_same_push, "reverted00001")
        self.assertEqual(d.candidate.git_commit, "git000000001")
        self.assertEqual(d.corroborations["hang_model_origin"], "5017c221a10c")
        orch._apply_backout_gate(d, seed)
        self.assertEqual(d.verdict.decision, Decision.abstain)

    def test_only_actionable_and_only_with_an_origin_and_a_busy_thread(self):
        d, _ = self._routed(decision=Decision.lead)
        self.assertEqual(d.candidate.node, "5017c221a10c")
        self.assertNotIn("hang_awaited_origin", d.corroborations)
        d, _ = self._routed(origin=None)
        self.assertEqual(d.candidate.node, "5017c221a10c")
        d, _ = self._routed(threads=(_IDLE_POOL,))
        self.assertEqual(d.candidate.node, "5017c221a10c")

    def test_the_age_gate_waives_itself_for_the_awaited_works_origin(self):
        d, seed = self._routed()
        seed = dict(seed, buildid="20250401000000", signature_first_seen_buildid="20220906224751",
                    candidate_pushdates={d.candidate.node: "2025-03-27T00:00:00+00:00"})
        with mock.patch("crashclouseau.sigage.pushdate_for_node",
                        return_value="2025-03-20T00:00:00+00:00") as pd:
            orch._apply_signature_age_gate(d, seed)
        pd.assert_called_once_with(d.candidate.node, seed["channel"])
        self.assertEqual(d.verdict.decision, Decision.actionable)
        self.assertEqual(d.corroborations["hang_bucket_age_waived"],
                         seed["signature_first_seen_buildid"])
        self.assertEqual(d.corroborations["origin_days_before_build"], 12)
        self.assertNotIn("actionable_origin_age", d.corroborations)

    def test_only_awaited_work_ensures_an_actionable_title(self):
        d = _actionable(["x/y.cpp"])
        orch._record_hang_awaited_work(d, _seed(_hang([_IDLE_POOL, _SUGGEST])))
        orch._ensure_actionable_title(d)
        self.assertEqual(d.verdict.title, _SUGGEST_TITLE)
        d = _actionable(["x/y.cpp"])
        d.verdict = d.verdict.model_copy(update={"mechanism": Claim(
            statement="`nsFoo::Bar` dereferences a null `mDoc` after the window unloads. "
                      "More text.", citations=[RefCitation(filename="x/y.cpp", line=1)])})
        orch._ensure_actionable_title(d)
        self.assertEqual(d.verdict.title, "")
        d = _actionable(["x/y.cpp"], title="mine")
        orch._ensure_actionable_title(d)
        self.assertEqual(d.verdict.title, "mine")
        d = _actionable(["x/y.cpp"], decision=Decision.lead)
        orch._ensure_actionable_title(d)
        self.assertEqual(d.verdict.title, "")

    def test_the_seed_asks_for_the_origin_only_on_a_watchdog_crash(self):
        with mock.patch.object(orch, "_hang_awaited_origin", wraps=orch._hang_awaited_origin), \
                mock.patch("crashclouseau.hang.awaited_origin", return_value=_ORIGIN) as blame:
            self.assertEqual(orch._hang_awaited_origin(_hang([_SUGGEST]), "release", _SIG),
                             _ORIGIN)
            blame.assert_called_once()
            fault = dict(_hang([_SUGGEST]), report_type="crash", moz_crash_reason=None)
            self.assertIsNone(orch._hang_awaited_origin(fault, "release", "mozilla::Foo::Bar"))
            self.assertEqual(blame.call_count, 1)
            self.assertIsNone(orch._hang_awaited_origin({}, "release", _SIG))


_META = {"id": 1866944, "keywords": ["meta", "crash"], "product": "Core",
         "creation_time": "2023-11-28T03:28:48Z", "regressed_by": []}
_UI = {"uuid": "37d5021a", "signature": _SIG, "channel": "release", "product": "Firefox",
       "version": "155.0.1", "buildid": "20260903215306"}


_RELATED_INGEST = [{"bug": 2073427, "via": ["suggest::store::SuggestStoreInner::ingest"]}]
_RELATED_INGEST_TEXT = "bug 2073427 (`suggest::store::SuggestStoreInner::ingest`)"


def _preview(dossier, meta_bugs=None, ui=_UI, **kw):
    with mock.patch.object(report_bug, "resolve_product_component",
                           return_value=("Core", "XPCOM")), \
            mock.patch.object(report_bug, "fetch_crash_reason",
                              return_value={"moz_crash_reason": "Shutdown hanging",
                                            "report_type": "hang"}), \
            mock.patch.object(report_bug, "fetch_signature_stats",
                              return_value=(False, {"count": 324, "installs": 119})), \
            mock.patch("crashclouseau.models.Node.authors_for", return_value={}), \
            mock.patch.object(report_bug, "_bugzilla_user",
                              return_value={"exists": True, "nick": "nika"}), \
            mock.patch.object(report_bug, "fetch_recent_channel_stats", return_value=None), \
            mock.patch.object(report_bug, "_component_activity", return_value=True), \
            mock.patch.object(report_bug, "_recent_fixes", return_value=50), \
            mock.patch.object(report_bug, "_component_triage_owner", return_value=None):
        return report_bug.build_bug_preview(ui, {"frames": [
            {"stackpos": 0, "function": "__psynch_cvwait", "filename": "", "line": 0,
             "module": "libsystem_kernel.dylib"}]}, dossier, meta_bugs=meta_bugs, **kw)


def _dossier(**over):
    work = hang.awaited_summary(_hang([_IDLE_POOL, _SUGGEST]))
    d = {"candidate": {"node": "5017c221a10c", "bug": 1747526, "author": "Nika Layzell"},
         "corroborations": {"hang_awaited_work": work, "candidate_in_pushlog_window": False},
         "verdict": {"decision": "actionable", "confidence": "probable",
                     "mechanism": {"statement": "`BackgroundEventTarget::Shutdown()` shuts the "
                                                "pool down with no timer, so the wait is "
                                                "unbounded. More words follow here.",
                                   "citations": []},
                     "consistency": {"statement": "The rate is flat.", "citations": []}}}
    d.update(over)
    return d


class TestTheBucketBug(unittest.TestCase):
    def test_an_actionable_title_comes_only_from_the_deterministic_awaited_thread(self):
        d = _dossier()
        d["verdict"]["title"] = "  Suggest ingest blocks   BgIOThreadPool shutdown "
        self.assertEqual(report_bug.bucket_title(d),
                         _SUGGEST_TITLE)
        d["verdict"]["title"] = ""
        self.assertEqual(report_bug.bucket_title(d), _SUGGEST_TITLE)
        d["corroborations"] = {}
        self.assertEqual(report_bug.bucket_title(d), "")
        d["verdict"]["mechanism"]["statement"] = "short"
        # Neither model claim becomes an actionable bucket title.
        self.assertEqual(report_bug.bucket_title(d), "")
        self.assertEqual(report_bug.bucket_title({}), "")

        # Non-actionable previews retain their historical free-text fallbacks.
        d["verdict"]["decision"] = "lead"
        d["verdict"]["title"] = "  Suggest ingest blocks   BgIOThreadPool shutdown "
        self.assertEqual(report_bug.bucket_title(d),
                         "Suggest ingest blocks BgIOThreadPool shutdown")

    def test_the_first_sentence_is_a_title(self):
        self.assertEqual(report_bug._first_sentence(
            "The [timer](https://x) in `backend.cpp` never fires. Then more."),
            "The timer in backend.cpp never fires")
        long = "word " * 60
        cut = report_bug._first_sentence(long)
        self.assertTrue(cut.endswith("...") and len(cut) <= 154)

    def test_the_title_reads_only_the_first_paragraph(self):
        self.assertEqual(report_bug._first_sentence(
            "`Foo::Bar` reads a null `mThing` when called after `Reset()`\n\n"
            "1. `Reset()` clears `mThing`.\n2. `Bar()` reads it."),
            "Foo::Bar reads a null mThing when called after Reset()")

    def test_the_opener_names_the_tracker_and_the_signature(self):
        text = report_bug.build_bucket_opener([_META], _SIG)
        self.assertTrue(text.startswith("Bucket of bug 1866944, filed without the signature"))
        self.assertIn("`[@ {}]`".format(_SIG), text)
        self.assertIn("This bug blocks the tracker", text)
        self.assertEqual(report_bug.build_bucket_opener([], _SIG), "")

    def test_the_awaited_block_prints_the_thread_that_matters(self):
        block = report_bug.build_awaited_work_block(_dossier()["corroborations"])
        self.assertTrue(block.startswith("The thread the main thread is waiting for -- thread 2 "
                                         "`BgIOThreadPool #510` (1 idle):"))
        self.assertIn("suggest::store::SuggestStoreInner<S>::ingest", block)
        self.assertIsNone(report_bug.build_awaited_work_block({}))
        self.assertIsNone(report_bug.build_awaited_work_block(
            {"hang_awaited_work": {"threads": 1, "busy": 0}}))

    def test_a_bucket_bug_is_named_for_its_cause_without_the_signature_and_blocks_the_meta(self):
        p = _preview(_dossier(), meta_bugs=[_META])
        self.assertEqual(p["title"], _SUGGEST_TITLE)
        self.assertEqual(p["cf_crash_signature"], "")
        self.assertEqual(p["blocked"], ["clouseau", 1866944])
        self.assertEqual(p["bucket"], {"meta_bugs": [1866944], "key": _KEY})
        self.assertTrue(p["comment"].startswith("Bucket of bug 1866944, filed without the "
                                                "signature"))
        self.assertIn("The thread the main thread is waiting for -- thread 2 `BgIOThreadPool "
                      "#510`", p["comment"])
        self.assertNotIn("please add it to the tracker", p["comment"])
        self.assertNotIn("Crash in [@", p["title"])
        self.assertNotIn("Other causes under the tracker", p["comment"])

    def test_the_bucket_preview_names_related_causes_in_the_opener(self):
        p = _preview(_dossier(), meta_bugs=[_META], bucket_related=_RELATED_INGEST)
        self.assertIn(_RELATED_INGEST_TEXT, p["comment"].split("\n\n", 1)[0])

    def test_the_bug_says_who_last_changed_the_awaited_work(self):
        d = _dossier(candidate={"node": "9583cc38e7cb", "bug": 1952588,
                                "author": "Drew Willcoxon <adw@mozilla.com>"})
        d["corroborations"]["hang_awaited_origin"] = _ORIGIN
        p = _preview(d, meta_bugs=[_META])
        self.assertIn("The work the main thread waits for -- `suggest::store::SuggestStoreInner<T>"
                      "::ingest` (" + _AS + "suggest/src/store.rs:636) -- was last changed by",
                      p["comment"])
        self.assertIn("(bug 1952588)", p["comment"])
        self.assertNotIn("The failing code comes from", p["comment"])
        # Without the routing record the regressor-era sentence stands.
        p = _preview(_dossier(), meta_bugs=[_META])
        self.assertIn("The failing code comes from", p["comment"])

    def test_the_regressor_filing_shape_takes_the_same_bucket_form(self):
        d = _dossier(verdict={"decision": "lead", "confidence": "probable",
                              "mechanism": {"statement": "x", "citations": []},
                              "needinfo_draft": "could you look?"})
        d["corroborations"]["candidate_in_pushlog_window"] = True
        p = _preview(d, meta_bugs=[_META])
        # Release's `[new in release]` mark is a statement about the signature: off.
        self.assertEqual(p["title"], _SUGGEST_TITLE)
        self.assertEqual(p["cf_crash_signature"], "")
        self.assertIn("Bucket of bug 1866944", p["comment"])
        self.assertIn("The thread the main thread is waiting for", p["comment"])

    def test_without_a_tracker_nothing_changes(self):
        p = _preview(_dossier())
        self.assertEqual(p["title"], "Crash in [@ {}]".format(_SIG))
        self.assertEqual(p["cf_crash_signature"], "[@ {}]".format(_SIG))
        self.assertEqual(p["blocked"], ["clouseau"])
        self.assertIsNone(p["bucket"])
        self.assertNotIn("Bucket of", p["comment"])
        # The awaited thread is printed on every hang bug, tracker or not.
        self.assertIn("The thread the main thread is waiting for", p["comment"])

    def test_a_tracker_but_nothing_to_name_falls_back_to_the_plain_form(self):
        # The page preview's shape; the filer itself declines before building it.
        d = _dossier(corroborations={})
        d["verdict"]["mechanism"]["statement"] = "short"
        d["verdict"]["consistency"]["statement"] = "short"
        p = _preview(d, meta_bugs=[_META])
        self.assertEqual(p["title"], "Crash in [@ {}]".format(_SIG))
        self.assertIsNone(p["bucket"])

    def test_an_empty_signature_is_not_posted(self):
        payload = bugzilla_apply._create_payload(
            {**_PREVIEW, "cf_crash_signature": "", "blocked": ["clouseau", 1866944]}, "")
        self.assertNotIn("cf_crash_signature", payload)
        payload = bugzilla_apply._create_payload(_PREVIEW, "")
        self.assertEqual(payload["cf_crash_signature"], "[@ Foo::Bar]")


class TestTheFilerRecordsTheBucket(_Base):
    def test_the_filing_carries_the_bucket_and_its_title(self):
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1866944, keywords=["meta"])]
        bucket = {**_PREVIEW, "title": _SUGGEST_TITLE, "cf_crash_signature": "",
                  "blocked": ["clouseau", 1866944],
                  "bucket": {"meta_bugs": [1866944], "key": "viaduct | request | make_request"}}
        with mock.patch("crashclouseau.report_bug.build_bug_preview", return_value=bucket):
            res = self._file(dossier={"candidate": {"node": "n"},
                                      "verdict": {"title": _SUGGEST_TITLE}})
        self.assertEqual((res["filed"], res["mode"]), (True, "new_bug"))
        self.assertEqual(res["bucket"], "viaduct | request | make_request")
        self.assertEqual(res["bucket_title"], _SUGGEST_TITLE)
        self.assertEqual(res["meta_bugs"], [1866944])
        self.assertEqual(self.created[0]["summary"], _SUGGEST_TITLE)
        self.assertNotIn("cf_crash_signature", self.created[0])
        # The tracker is linked in the create's `blocks`, beside the `clouseau` alias.
        self.assertEqual(self.created[0]["blocks"], ["clouseau", 1866944])
        self.assertEqual([c for _, c in self.puts if "blocks" in c], [])

    def test_a_bucket_with_no_key_is_one_bug_per_signature(self):
        # A non-hang bucket-holder signature: our earlier bucket bug carries a title and no
        # key. A later run titles the same cause differently; that is not a second bucket.
        bugzilla_apply._open_bugs_for_signature.return_value = [_bug(1472062, keywords=["meta"])]
        bugzilla_apply.models.Dossier.already_filed_for_signature.return_value = {
            "bug": 2070317, "uuid": "u-0", "bucket_title": "Nursery eviction fails under X"}
        res = self._file(dossier={"candidate": {"node": "n"},
                                  "verdict": {"title": "Nursery chunk allocation fails under X"}},
                         comment_on_existing=False)
        self.assertFalse(res["filed"])
        self.assertIn("already filed bug 2070317", res["skipped"])
        # The lookup was asked for THIS title, so a same-title filing is preferred if one exists.
        bugzilla_apply.models.Dossier.already_filed_for_signature.assert_any_call(
            "Foo::Bar", bucket=None, bucket_title="Nursery chunk allocation fails under X")


class TestTheSpikeFilerBucketMode(_FilerBase):
    def _held(self):
        return mock.patch.object(bugzilla_apply, "_open_bugs_for_signature", return_value=[_META])

    def test_a_grounded_spike_on_a_held_signature_files_a_bucket_bug(self):
        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["mode"], "spike_new_bug")
        self.assertEqual(res["meta_bugs"], [1866944])
        self.assertEqual(res["bucket_title"],
                         "The buffer allocator rewrite made a fresh content process OOM")
        payload = self.created[0]
        self.assertEqual(payload["summary"], res["bucket_title"])
        self.assertNotIn("cf_crash_signature", payload)
        self.assertTrue(payload["description"].startswith("Bucket of bug 1866944, filed without "
                                                          "the signature"))
        self.assertNotIn("please add it to the tracker", payload["description"])
        self.assertEqual(res["blocks"], ["clouseau", 1866944])

    def test_a_hang_takes_its_title_from_the_awaited_thread(self):
        self.brief["raw_crash"] = _hang([_IDLE_POOL, _SUGGEST])
        self.brief["is_hang"] = True
        check = {"bug": None, "related": _RELATED_INGEST}
        with self._held(), mock.patch.object(se, "_bucket_match", return_value=(None, check)):
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["mode"], "spike_new_bug")
        self.assertEqual(self.created[0]["summary"], _SUGGEST_TITLE)
        self.assertEqual(res["bucket"], _KEY)
        self.assertEqual(res["same_defect_check"], check)
        self.assertIn(_RELATED_INGEST_TEXT, self.created[0]["description"])
        self.assertIn("The thread the main thread is waiting for -- thread 2 `BgIOThreadPool "
                      "#510`", self.created[0]["description"])

    def test_a_later_spike_in_the_same_bucket_uses_the_bucket_bug(self):
        self.brief["raw_crash"] = _hang([_IDLE_POOL, _SUGGEST])
        self.brief["is_hang"] = True
        se.models.SpikeEscalation.prior_bug_for.return_value = {
            "bug": 2073426, "bucket": _KEY, "bucket_title": _SUGGEST_TITLE}
        se._bug_state.return_value = {
            "id": 2073426, "status": "NEW", "resolution": "", "resolved": None,
            "assigned_to": ""}
        bugzilla_apply._bugs_by_id.return_value = [{"id": 2073426, "resolution": ""}]

        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)

        self.assertEqual((res["bug"], res["mode"], res["venue_kind"]),
                         (2073426, "spike_comment", "own_bucket"))
        self.assertEqual(self.created, [])
        self.assertEqual(self.comments[0][0], 2073426)
        se.models.SpikeEscalation.prior_bug_for.assert_called_with(
            ["mozilla::Foo::Bar"], bucket=_KEY, bucket_title=_SUGGEST_TITLE)

    def test_a_spike_bucket_with_no_key_matches_ours_by_title_or_declines(self):
        # `mozilla::Foo::Bar` is not a hang, so the bucket has no stack key and its title is the
        # investigator's sentence. Our earlier spike bug under the SAME title is the venue; under
        # ANOTHER title it is not a second bucket but an unknown one, and nothing is written.
        title = "The buffer allocator rewrite made a fresh content process OOM"
        se._bug_state.return_value = {"id": 88, "status": "NEW", "resolution": "",
                                      "resolved": None, "assigned_to": ""}
        bugzilla_apply._bugs_by_id.return_value = [{"id": 88, "resolution": ""}]
        se.models.SpikeEscalation.prior_bug_for.return_value = {
            "bug": 88, "bucket": "", "bucket_title": title}
        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual((res["bug"], res["mode"], res["venue_kind"]), (88, "spike_comment",
                                                                        "own_bucket"))
        self.comments.clear()
        se.models.SpikeEscalation.prior_bug_for.return_value = {
            "bug": 88, "bucket": "", "bucket_title": "A fresh content process OOMs on start"}
        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual((res["filed"], res["bug"], res["venue_kind"]),
                         (False, 88, "own_unknown_bucket"))
        self.assertIn("not recorded as this bucket", res["skipped"])
        self.assertEqual((self.created, self.comments), ([], []))
        # An older caller shape -- a bare bug id -- is an unknown bucket too.
        se.models.SpikeEscalation.prior_bug_for.return_value = 88
        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["venue_kind"], "own_unknown_bucket")

    def test_our_dismissed_bug_is_the_venue_only_for_its_own_bucket(self):
        title = "The buffer allocator rewrite made a fresh content process OOM"
        se._bug_state.return_value = {"id": 88, "status": "RESOLVED", "resolution": "WONTFIX",
                                      "resolved": None, "assigned_to": ""}
        bugzilla_apply._bugs_by_id.return_value = [{"id": 88, "resolution": "WONTFIX"}]
        se.models.SpikeEscalation.prior_bug_for.return_value = {
            "bug": 88, "bucket": "", "bucket_title": title}
        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual((res["bug"], res["mode"], res["venue_kind"]),
                         (88, "spike_comment", "own_dismissed"))
        self.comments.clear()
        se.models.SpikeEscalation.prior_bug_for.return_value = {
            "bug": 88, "bucket": "", "bucket_title": "A fresh content process OOMs on start"}
        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["mode"], "spike_new_bug")
        self.assertEqual(self.comments, [])

    def test_a_spike_with_nothing_to_name_goes_to_the_tracker_as_a_comment(self):
        for findings, grounded in ((None, False), (self.findings, False),
                                   (SpikeFindings(summary="short"), True)):
            with self.subTest(findings=findings, grounded=grounded), self._held():
                self.created.clear()
                self.comments.clear()
                res = se.file_spike_bug(_esc(), self.brief, findings, grounded=grounded)
                self.assertEqual((res["filed"], res["bug"], res["mode"], res["venue_kind"]),
                                 (True, 1866944, "spike_comment", "meta"))
                self.assertIsNone(res["needinfo"], "the tracker's people are not needinfo'd")
                self.assertEqual(self.created, [])
                self.assertIn("crash volume spiked", self.comments[0][1])

    def test_a_spike_whose_population_faults_at_poison_is_not_posted_publicly(self):
        self.brief["raw_crash"] = {"address": "0x34ccd3c5c0000080"}
        self.brief["poison_population"] = {"reports": 73, "poison": 9, "names": 0, "days": 182}
        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, None, grounded=False)
        self.assertFalse(res["filed"])
        self.assertIn("9 of 73", res["memory_unsafe_signals"][0])
        self.assertEqual(self.comments, [])
        self.assertEqual(self.created, [])

    def test_an_unnamed_memory_safety_spike_is_not_posted_to_the_public_tracker(self):
        self.brief["raw_crash"] = {
            "json_dump": {"crash_info": {"address": "0xe5e5e5e5e5e5e5e5"}}}
        with self._held():
            res = se.file_spike_bug(_esc(), self.brief, None, grounded=False)
        self.assertFalse(res["filed"])
        self.assertIn("not posted publicly", res["skipped"])
        self.assertTrue(res["memory_unsafe_signals"])
        self.assertEqual(self.comments, [])
        self.assertEqual(self.created, [])

    def test_our_public_bug_that_dropped_the_signature_is_not_a_venue(self):
        # 2071528 after Jens made it the audio-session bucket: open, public, no signature. Our
        # `nsSegmentedBuffer` spike went onto it the next day through `own_restricted`.
        with mock.patch.object(se.models.Dossier, "already_filed_for_signature",
                               return_value={"uuid": "u-0", "bug": 2071528}), \
                mock.patch.object(se, "_bug_state", return_value={
                    "id": 2071528, "status": "NEW", "resolution": "", "resolved": None,
                    "assigned_to": ""}), \
                mock.patch.object(bugzilla_apply, "_bugs_by_id",
                                  return_value=[{"id": 2071528, "resolution": ""}]):
            below = se.resolve_venue_below_public(["mozilla::Foo::Bar"], "Firefox",
                                                  "20260903093145", "tok")
            self.assertIsNone(below)
            res = se.file_spike_bug(_esc(), self.brief, self.findings, grounded=True)
        self.assertEqual(res["mode"], "spike_new_bug")
        self.assertEqual(self.comments, [])

    def test_venue_note_no_longer_explains_the_tracker_away(self):
        self.assertIsNone(spike_report.venue_note(meta_bugs=[_META]))
        self.assertEqual(spike_report.spike_bucket_title(
            {"raw_crash": _hang([_SUGGEST])}, None), _SUGGEST_TITLE)
        self.assertEqual(spike_report.spike_bucket_title({"raw_crash": {}}, None), "")

    def test_an_ordinary_spike_inside_a_spin_loop_has_no_awaited_work_bucket(self):
        raw = _hang([_SUGGEST], report_type="crash", signature="mozilla::Foo::Bar",
                    moz_crash_reason="MOZ_CRASH(oops)")
        brief = {"signature": "mozilla::Foo::Bar", "raw_crash": raw}
        self.assertEqual(spike_report.spike_bucket_title(brief, None), "")
        self.assertEqual(spike_report.spike_bucket_key(brief), "")


class TestTheBackfill(unittest.TestCase):
    """`bin/backfill_bucket.py`: the identity a pre-bucket filing gets, from its own report."""

    def test_the_fields_come_from_the_awaited_work_or_the_overrides(self):
        raw = _hang([_IDLE_POOL, _SUGGEST])
        self.assertEqual(backfill.fields_for(raw), {"bucket": _KEY, "bucket_title": _SUGGEST_TITLE})
        # 2069191's report: the socket thread was idle, so there is no key; the bug's own summary
        # (as its owner retitled it) is the title, and nothing else is invented.
        idle = _hang([_SOCKET_IDLE], spin="default: nsHttpConnectionMgr::Shutdown")
        self.assertEqual(backfill.fields_for(idle, title="Socket thread priority event queue "
                                                         "could starve shutdown"),
                         {"bucket": "", "bucket_title": "Socket thread priority event queue "
                                                        "could starve shutdown"})
        self.assertEqual(backfill.fields_for({}), {"bucket": "", "bucket_title": ""})
        self.assertEqual(backfill.fields_for(raw, bucket="k")["bucket"], "k")

    def test_it_fills_only_what_is_missing_unless_forced(self):
        filing = {"filed": True, "bug": 2073349, "signature": _SIG}
        out, changed = backfill.apply_fields(filing, {"bucket": "k", "bucket_title": "t"})
        self.assertTrue(changed)
        self.assertEqual((out["bucket"], out["bucket_title"], out["bug"]), ("k", "t", 2073349))
        self.assertNotIn("bucket", filing, "the record passed in is not mutated")
        out2, changed = backfill.apply_fields(out, {"bucket": "other", "bucket_title": "t"})
        self.assertFalse(changed)
        self.assertEqual(out2["bucket"], "k")
        out3, changed = backfill.apply_fields(out, {"bucket": "other", "bucket_title": ""},
                                              force=True)
        self.assertTrue(changed)
        self.assertEqual((out3["bucket"], out3["bucket_title"]), ("other", "t"),
                         "an empty value never overwrites a recorded one, even forced")
        self.assertEqual(backfill._pairs(["2069191=Some title=with equals"]),
                         {2069191: "Some title=with equals"})

    def test_a_later_comment_cannot_give_the_bug_a_second_bucket_identity(self):
        # 2071528 was created from the audio-session report, then received an incorrectly routed
        # nsSegmentedBuffer spike comment. The creator alone defines the bug; both ledger rows
        # receive that canonical identity and the comment's crash is never read.
        creator = {"table": "dossier", "uuid": "audio", "row": object(),
                   "filing": {"filed": True, "bug": 2071528, "mode": "new_bug"}}
        comment = {"table": "spike", "uuid": "segmented", "row": object(),
                   "filing": {"filed": True, "bug": 2071528, "mode": "spike_comment"}}
        audio = _hang(
            [_AUDIO], spin="default: nsThreadPool::ShutdownWithTimeout BackgroundThreadPool")
        reads = []

        def read(uuid):
            reads.append(uuid)
            if uuid == "audio":
                return audio
            return _hang([_CUPS_MUTEX])

        source, fields = backfill.canonical_fields([comment, creator], read)
        self.assertIs(source, creator)
        self.assertEqual(reads, ["audio"])
        self.assertEqual(fields["bucket"], "mozilla::widget::WinAudioSession::Create | "
                                           "LRPC_CASSOCIATION::AlpcConnect")
        filled = [backfill.apply_fields(r["filing"], fields)[0]
                  for r in (creator, comment)]
        self.assertEqual({r["bucket"] for r in filled}, {fields["bucket"]})

    def test_an_ambiguous_creation_ledger_is_refused(self):
        with self.assertRaisesRegex(ValueError, "exactly one new-bug record"):
            backfill.canonical_fields([
                {"uuid": "u", "filing": {"mode": "spike_comment"}},
            ], lambda uuid: {})


# ---------------------------------------------------------------------------------------------
# Regression shapes from bugs 2073276 and 2074041: a Windows thread past `ThreadFunc`, and
# sampled main-thread work when the spin stack names no awaited thread.

# Thread 58 of e8d243bc-b984-442d-9bcd-545ac0260917 (bug 2073276, Windows), in shape: no
# `nsThread::ThreadFunc`, no `NS_ProcessNextEvent`; `_PR_NativeRunThread` at pruthr.c:435 is
# AFTER `startFunc` returned.
_EXITED_SQLDB = {"thread_name": "sqldb:domain_to_categories.sqlite #7", "frames": [
    _f("NtWaitForSingleObject", "ntdll.dll"),
    _f("WaitForSingleObjectEx", "KERNELBASE.dll"),
    _f("_PR_NativeRunThread(void*)", "nss3.dll", "nsprpub/pr/src/threads/combined/pruthr.c", 435),
    _f("pr_root(void*)", "nss3.dll", "nsprpub/pr/src/md/windows/w95thred.c", 137),
    _f("thread_start<unsigned int (__cdecl*)(void *),1>", "ucrtbase.dll"),
    _f("BaseThreadInitThunk", "kernel32.dll"),
    _f("RtlUserThreadStart", "ntdll.dll"),
]}
# Thread 48 of the same dump is still inside its event loop, unlike `_EXITED_SQLDB`.
_IDLE_SQLDB = {"thread_name": "sqldb:places.sqlite #1", "frames": [
    _f("ZwWaitForAlertByThreadId", "ntdll.dll"),
    _f("RtlWaitOnAddress", "ntdll.dll"),
    _f("WaitOnAddress", "KERNELBASE.dll"),
    _f("mozilla::detail::ConditionVariableImpl::wait(mozilla::detail::MutexImpl&)", "xul.dll",
       "mozglue/misc/ConditionVariable_futex.cpp", 26),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "xul.dll", "xpcom/threads/nsThreadUtils.cpp", 471),
    _f("mozilla::ipc::MessagePumpForNonMainThreads::Run(base::MessagePump::Delegate*)", "xul.dll",
       "ipc/glue/MessagePump.cpp", 327),
    _f("MessageLoop::RunHandler()", "xul.dll", "ipc/chromium/src/base/message_loop.cc", 364),
    _f("nsThread::ThreadFunc(void*)", "xul.dll", "xpcom/threads/nsThread.cpp", 375),
    _f("_PR_NativeRunThread(void*)", "nss3.dll", "nsprpub/pr/src/threads/combined/pruthr.c", 403),
    _f("pr_root(void*)", "nss3.dll", "nsprpub/pr/src/md/windows/w95thred.c", 137),
    _f("BaseThreadInitThunk", "kernel32.dll"),
    _f("RtlUserThreadStart", "ntdll.dll"),
]}
# The main thread of the same dump: NOT parked -- processing a PBackground message inside the
# nested `nsThread::Shutdown` spin that waits for the exited thread's ack.
_MAIN_JOINING = {"thread_name": "MainThread", "frames": [
    _f("ZwUserPostMessage", "win32u.dll"),
    _f("PostMessageW", "user32.dll"),
    _f("nsThread::Dispatch(already_AddRefed<nsIRunnable>, nsIEventTarget::DispatchFlags)",
       "xul.dll", "xpcom/threads/nsThread.cpp", 702),
    _f("mozilla::MozPromise<bool,nsresult,1>::Private::Resolve<bool>(bool&&, "
       "mozilla::StaticString)", "xul.dll", "xpcom/threads/MozPromise.h", 1389),
    _f("mozilla::dom::ClientHandle::OnShutdownThing()", "xul.dll",
       "dom/clients/manager/ClientHandle.cpp", 65),
    _f("mozilla::ipc::IProtocol::ActorDisconnected(mozilla::ipc::IProtocol::ActorDestroyReason)",
       "xul.dll", "ipc/glue/ProtocolUtils.cpp", 614),
    _f("mozilla::dom::PClientHandleChild::OnMessageReceived(IPC::Message const&)", "xul.dll",
       "ipc/ipdl/PClientHandleChild.cpp", 336),
    _f("mozilla::ipc::MessageChannel::MessageTask::Run()", "xul.dll",
       "ipc/glue/MessageChannel.cpp", 1614),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "xul.dll", "xpcom/threads/nsThreadUtils.cpp", 471),
    _f("nsThread::Shutdown()", "xul.dll", "xpcom/threads/nsThread.cpp", 921),
    _f("mozilla::storage::Connection::shutdownAsyncThread()", "xul.dll",
       "storage/mozStorageConnection.cpp", 1639),
    _f("XREMain::XRE_main(int, char**, mozilla::BootstrapConfig const&)", "xul.dll",
       "toolkit/xre/nsAppRunner.cpp", 6602),
]}
_SQLDB_SPIN = ("default: nsThread::Shutdown: sqldb:tabnotes.sqlite #9|nsThread::Shutdown: "
               "sqldb:domain_to_categories.sqlite #7")
_EXITED_TITLE = ("sqldb:domain_to_categories.sqlite finished its run loop; join pending while "
                 "the main thread is busy in mozilla::dom::ClientHandle::OnShutdownThing")

# The main thread of 0150350b-4dec-4c2f-8c7f-df3b40260918 (bug 2074041): caught in a cache
# entry's certificate-chain destructor inside a content process's synchronous actor teardown.
_MAIN_TEARDOWN = {"thread_name": "MainThread", "frames": [
    _f("nsNSSCertificate::Release()", "xul.dll", "security/manager/ssl/nsNSSCertificate.cpp", 54),
    _f("mozilla::psm::TransportSecurityInfo::~TransportSecurityInfo()", "xul.dll",
       "security/manager/ssl/TransportSecurityInfo.h", 57),
    _f("mozilla::net::CacheEntry::~CacheEntry()", "xul.dll", "netwerk/cache2/CacheEntry.cpp", 237),
    _f("mozilla::net::CacheEntryHandle::Release()", "xul.dll", "netwerk/cache2/CacheEntry.cpp", 47),
    dict(_f("mozilla::net::PNeckoParent::DeallocManagee(IPCMessageStart, mozilla::ipc::IProtocol*)",
            "xul.dll"),
         file="s3:gecko-generated-sources:2863d390e37f/ipc/ipdl/PNeckoParent.cpp:", line=1000),
    _f("mozilla::ipc::IProtocol::ActorDisconnected(mozilla::ipc::IProtocol::ActorDestroyReason)",
       "xul.dll", "ipc/glue/ProtocolUtils.cpp", 616),
    _f("mozilla::ipc::MessageChannel::NotifyChannelClosed(mozilla::ReleasableMonitorAutoLockBase"
       "<mozilla::Monitor>&)", "xul.dll", "ipc/glue/MessageChannel.cpp", 2289),
    _f("mozilla::ipc::MessageChannel::Close()", "xul.dll", "ipc/glue/MessageChannel.cpp", 2261),
    _f("mozilla::dom::ContentParent::ShutDownProcess(mozilla::dom::ContentParent::ShutDownMethod)",
       "xul.dll", "dom/ipc/ContentParent.cpp", 1766),
    _f("mozilla::dom::PContentParent::OnMessageReceived(IPC::Message const&)", "xul.dll",
       "ipc/ipdl/PContentParent.cpp", 10622),
    _f("mozilla::ipc::MessageChannel::MessageTask::Run()", "xul.dll",
       "ipc/glue/MessageChannel.cpp", 1614),
    _f("NS_ProcessNextEvent(nsIThread*, bool)", "xul.dll", "xpcom/threads/nsThreadUtils.cpp", 471),
    _f("nsThreadManager::SpinEventLoopUntilInternal(nsTSubstring<char> const&, "
       "nsINestedEventLoopCondition*, mozilla::ShutdownPhase)", "xul.dll",
       "xpcom/threads/nsThreadManager.cpp", 706),
    _f("nsObserverService::NotifyObservers(nsISupports*, char const*, char16_t const*)", "xul.dll",
       "xpcom/ds/nsObserverService.cpp", 286),
    _f("mozilla::AppShutdown::AdvanceShutdownPhaseInternal(mozilla::ShutdownPhase, bool, "
       "char16_t const*, nsCOMPtr<nsISupports> const&)", "xul.dll", "xpcom/base/AppShutdown.cpp",
       440),
]}
_ASYNC_SPIN = "default: AsyncShutdown Spinner for quit-application"
_TEARDOWN_TITLE = ("mozilla::net::CacheEntryHandle::Release during mozilla::dom::ContentParent::"
                   "ShutDownProcess inside nsNSSCertificate::Release")
_MAIN_ORIGIN = {"node": "c0ffee000001", "bug": 1234567, "author": "Necko Dev <necko@mozilla.com>",
                "author_email": "necko@mozilla.com", "path": "netwerk/cache2/CacheEntry.cpp",
                "line": 47, "function": "mozilla::net::CacheEntryHandle::Release", "stackpos": 3,
                "desc": "Bug 1234567 - cache entry handles. r=x", "source": "main"}


def _main_hang(main, threads, spin, **over):
    """A hang whose MAIN thread is *main* rather than the parked ``_MAIN``."""
    raw = _hang(threads, spin=spin, **over)
    raw["json_dump"]["threads"][0] = main
    return raw


class TestTheMainThreadSubjects(unittest.TestCase):
    def test_an_exited_thread_is_not_idle_in_its_loop(self):
        self.assertTrue(hang.has_exited(_EXITED_SQLDB["frames"]))
        self.assertTrue(hang.is_idle(_EXITED_SQLDB["frames"]))
        for t in (_IDLE_SQLDB, _IDLE_POOL, _SUGGEST):
            self.assertFalse(hang.has_exited(t["frames"]), t["thread_name"])
        # pthread `_pt_root` returns; it does not prove the Windows join-wait state.
        self.assertFalse(hang.has_exited([
            _f("__psynch_cvwait", "libsystem_kernel.dylib"),
            _f("_pt_root", "libnss3.dylib"),
        ]))
        self.assertFalse(hang.has_exited([
            _f("WaitForSingleObjectEx", "KERNELBASE.dll"),
            _f("_PR_NativeRunThread(void*)", "nss3.dll",
               "nsprpub/pr/src/threads/combined/pruthr.c", 403),
        ]))
        self.assertFalse(hang.has_exited([]))

    def test_the_summary_says_the_awaited_thread_has_exited(self):
        raw = _main_hang(_MAIN_JOINING, [_IDLE_SQLDB, _EXITED_SQLDB], _SQLDB_SPIN)
        s = hang.awaited_summary(raw)
        self.assertEqual((s["name"], s["threads"], s["busy"], s["idle"], s["exited"]),
                         ("sqldb:domain_to_categories.sqlite #7", 1, 0, 1, 1))
        self.assertEqual(s["exited_thread"]["name"], "sqldb:domain_to_categories.sqlite #7")
        self.assertNotIn("thread", s)
        # Different main-thread samples remain distinct buckets.
        self.assertEqual(s["bucket"], "unjoined | sqldb:domain_to_categories.sqlite | "
                                      "mozilla::dom::ClientHandle::OnShutdownThing | "
                                      "ZwUserPostMessage")
        self.assertEqual(s["title"], _EXITED_TITLE)
        self.assertEqual(s["main"]["machinery"], "nsThread::Shutdown")
        self.assertIn("dom/clients/manager/ClientHandle.cpp", s["files"])
        self.assertEqual(s["main"]["machinery_files"],
                         ["ipc/glue/ProtocolUtils.cpp", "xpcom/threads/nsThread.cpp"])
        # With a parked main thread, the dump does not explain the pending handshake.
        s = hang.awaited_summary(_hang([_EXITED_SQLDB], spin=_SQLDB_SPIN))
        self.assertNotIn("main", s)
        self.assertEqual(s["bucket"], "unjoined | sqldb:domain_to_categories.sqlite")
        self.assertEqual(s["title"], "sqldb:domain_to_categories.sqlite finished its run loop; "
                                     "nsThread::Shutdown has not completed its join")
        self.assertEqual(s["files"], [])
        # An idle thread in its loop is still the old shape: counts only, no subject.
        s = hang.awaited_summary(_hang([_IDLE_SQLDB],
                                       spin="default: nsThread::Shutdown: sqldb:places.sqlite #1"))
        self.assertEqual((s["idle"], s["exited"]), (1, 0))
        self.assertNotIn("title", s)

    def test_the_prompt_says_exited_not_idle(self):
        raw = _main_hang(_MAIN_JOINING, [_EXITED_SQLDB], _SQLDB_SPIN)
        origin = dict(_MAIN_ORIGIN, path="dom/clients/manager/ClientHandle.cpp", stackpos=4)
        text = "\n".join(triage._awaited_work_lines(raw, origin))
        self.assertIn("RUN LOOP HAS EXITED", text)
        self.assertIn("nsThreadShutdownAckEvent", text)
        self.assertNotIn("idle in its own event loop", text)
        self.assertIn("mozilla::dom::ClientHandle::OnShutdownThing()", text)
        self.assertIn(_EXITED_TITLE, text)
        self.assertIn("THIS is the `candidate`", text)
        text = "\n".join(triage._awaited_work_lines(_hang([_EXITED_SQLDB], spin=_SQLDB_SPIN)))
        self.assertIn("does not show why the ACK/join handshake had not completed", text)

    def test_main_work_is_the_frames_above_the_machinery(self):
        found = hang.main_work(_MAIN_TEARDOWN["frames"])
        self.assertEqual(
            [hang.clean_symbol(f["function"]) for f in found["frames"]],
            ["nsNSSCertificate::Release",
             "mozilla::psm::TransportSecurityInfo::~TransportSecurityInfo",
             "mozilla::net::CacheEntry::~CacheEntry", "mozilla::net::CacheEntryHandle::Release"])
        # The subject frame: not the innermost machinery frame (`ActorDisconnected`), not the
        # lower-tier channel close.
        self.assertEqual(hang.clean_symbol(found["machinery"]["function"]),
                         "mozilla::dom::ContentParent::ShutDownProcess")
        # A parked main thread; an unsymbolised top frame; work with no shutdown frame under it.
        self.assertIsNone(hang.main_work(_MAIN["frames"]))
        self.assertIsNone(hang.main_work([{"module": "win32u.dll"}] + _MAIN_TEARDOWN["frames"]))
        self.assertIsNone(hang.main_work(_MAIN_TEARDOWN["frames"][:5]))

    def test_a_running_main_thread_with_no_awaited_thread_is_the_subject(self):
        raw = _main_hang(_MAIN_TEARDOWN, [_IDLE_POOL], _ASYNC_SPIN)
        s = hang.awaited_summary(raw)
        self.assertIsNone(s["target"])
        self.assertEqual(s["title"], _TEARDOWN_TITLE)
        self.assertEqual(s["bucket"],
                         "mozilla::net::CacheEntryHandle::Release | nsNSSCertificate::Release")
        self.assertEqual(s["files"], ["netwerk/cache2/CacheEntry.cpp",
                                      "security/manager/ssl/TransportSecurityInfo.h",
                                      "security/manager/ssl/nsNSSCertificate.cpp"])
        # The old answer for this dump: nothing at all.
        self.assertIsNone(hang.awaited_summary(_hang([_IDLE_POOL], spin=_ASYNC_SPIN)))
        # An AsyncShutdownTimeout aborts ON the main thread: its top frames are the abort, not
        # a sample of work, so the shape is only read under a `shutdownhang |` signature.
        self.assertIsNone(hang.awaited_summary(_main_hang(
            _MAIN_TEARDOWN, [], _ASYNC_SPIN,
            signature="AsyncShutdownTimeout | quit-application | Foo")))
        text = "\n".join(triage._awaited_work_lines(raw, _MAIN_ORIGIN))
        self.assertIn("MAIN THREAD RUNNING", text)
        self.assertIn("AsyncShutdown Spinner for quit-application", text)
        self.assertIn("sampled work precedes", text)
        self.assertIn(_TEARDOWN_TITLE, text)
        self.assertIn("changeset c0ffee000001 (bug 1234567)", text)

    def test_the_bug_prints_the_exited_thread_and_reads_the_running_main_thread(self):
        raw = _main_hang(_MAIN_JOINING, [_EXITED_SQLDB], _SQLDB_SPIN)
        block = report_bug.build_awaited_work_block(
            {"hang_awaited_work": hang.awaited_summary(raw)})
        self.assertIn("has finished its run loop", block)
        self.assertIn("_PR_NativeRunThread", block)
        self.assertIn("inside `nsThread::Shutdown`", block)
        raw = _main_hang(_MAIN_TEARDOWN, [], _ASYNC_SPIN)
        block = report_bug.build_awaited_work_block(
            {"hang_awaited_work": hang.awaited_summary(raw)})
        self.assertIn("not parked in a wait", block)
        self.assertIn("`mozilla::dom::ContentParent::ShutDownProcess`", block)
        # The frames block above it already prints the main thread: no second copy.
        self.assertNotIn("```", block)

    def test_an_actionable_verdict_is_routed_by_the_main_threads_work(self):
        # Bug 2074041 as the model wrote it: candidate 5017c221a10c / bug 1747526 / nika, the
        # blame of an `ipc/glue` line, with the work's own file cited beside it.
        d = _actionable(["ipc/glue/ProtocolUtils.cpp", "security/manager/ssl/nsNSSCertificate.cpp"])
        seed = dict(_seed(_main_hang(_MAIN_TEARDOWN, [_IDLE_POOL], _ASYNC_SPIN)),
                    hang_awaited_origin=_MAIN_ORIGIN)
        orch._record_hang_awaited_work(d, seed)
        orch._apply_hang_origin_gate(d, seed)
        self.assertEqual((d.candidate.node, d.candidate.bug, d.candidate.author_email),
                         ("c0ffee000001", 1234567, "necko@mozilla.com"))
        self.assertEqual(d.corroborations["hang_model_origin"], "5017c221a10c")
        self.assertEqual(d.corroborations["hang_awaited_origin"]["source"], "main")
        self.assertEqual(d.verdict.title, _TEARDOWN_TITLE)
        # ...and a mechanism that cites the work stands.
        orch._apply_hang_wait_gate(d, seed)
        self.assertEqual(d.verdict.decision, Decision.actionable)

    def test_a_machinery_only_mechanism_abstains_even_with_no_awaited_thread(self):
        # 2074041's mechanism: `ProtocolUtils.cpp` 601-616 and `MessageChannel::Close`.
        d = _actionable(["ipc/glue/ProtocolUtils.cpp", "ipc/glue/MessageChannel.cpp"])
        seed = _seed(_main_hang(_MAIN_TEARDOWN, [_IDLE_POOL], _ASYNC_SPIN))
        orch._record_hang_awaited_work(d, seed)
        orch._apply_hang_wait_gate(d, seed)
        self.assertEqual((d.verdict.decision, d.verdict.abstain_kind),
                         (Decision.abstain, AbstainKind.pre_existing))
        self.assertIn("main thread's own work above the shutdown machinery",
                      d.verdict.abstain_reason)
        # No subject recorded at all (parked main thread, a spinner naming no thread): the
        # machinery prefixes alone decide.
        d = _actionable(["xpcom/threads/nsThreadManager.cpp", "dom/ipc/ContentParent.cpp"])
        seed = _seed(_hang([_IDLE_POOL], spin=_ASYNC_SPIN))
        orch._record_hang_awaited_work(d, seed)
        self.assertNotIn("hang_awaited_work", d.corroborations)
        orch._apply_hang_wait_gate(d, seed)
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertIn("no specific awaited or main-thread work was extracted",
                      d.verdict.abstain_reason)
        # ...a citation off the machinery stands there, and a fault is never touched.
        d = _actionable(["xpcom/threads/nsThreadManager.cpp", "netwerk/cache2/CacheEntry.cpp"])
        orch._apply_hang_wait_gate(d, seed)
        self.assertEqual(d.verdict.decision, Decision.actionable)
        d = _actionable(["xpcom/threads/nsThreadManager.cpp"])
        fault = dict(_hang([_IDLE_POOL], spin=""), report_type="crash", moz_crash_reason=None)
        orch._apply_hang_wait_gate(d, _seed(fault, signature="mozilla::Foo::Bar"))
        self.assertEqual(d.verdict.decision, Decision.actionable)
        # Nor is any other watchdog crash: an AsyncShutdownTimeout aborted on the main thread
        # itself, so "the spin-loop stack names no awaited thread" is not a sentence about it,
        # and an `ipc/glue`-only mechanism may be exactly right there.
        d = _actionable(["ipc/glue/ProtocolUtils.cpp"])
        timeout = _hang([_IDLE_POOL], spin="",
                        signature="AsyncShutdownTimeout | quit-application | Foo")
        orch._apply_hang_wait_gate(d, _seed(timeout, signature=timeout["signature"]))
        self.assertEqual(d.verdict.decision, Decision.actionable)

    def test_the_awaited_threads_work_may_live_under_a_machinery_directory(self):
        # The IPC launch thread: its work IS `ipc/glue`. Widening the prefixes to `ipc/glue/`
        # must not turn a mechanism about it into "the wait".
        launch = {"thread_name": "BgIOThreadPool #7", "frames": [
            _f("__psynch_cvwait", "libsystem_kernel.dylib"),
            _f("mozilla::ipc::GeckoChildProcessHost::WaitUntilConnected(int)", "XUL",
               "ipc/glue/GeckoChildProcessHost.cpp", 690),
            _f("mozilla::ipc::GeckoChildProcessHost::SyncLaunch(std::vector<std::string>, int)",
               "XUL", "ipc/glue/GeckoChildProcessHost.cpp", 612),
            _f("nsThreadPool::Run()", "XUL", "xpcom/threads/nsThreadPool.cpp", 442),
            _f("nsThread::ThreadFunc(void*)", "XUL", "xpcom/threads/nsThread.cpp", 375),
            _f("_pt_root", "libnss3.dylib"),
        ]}
        d = _actionable(["xpcom/threads/nsThreadPool.cpp", "ipc/glue/GeckoChildProcessHost.cpp"])
        seed = _seed(_hang([_IDLE_POOL, launch]))
        orch._record_hang_awaited_work(d, seed)
        self.assertEqual(d.corroborations["hang_awaited_work"]["files"],
                         ["ipc/glue/GeckoChildProcessHost.cpp"])
        orch._apply_hang_wait_gate(d, seed)
        self.assertEqual(d.verdict.decision, Decision.actionable)
        # A file the main thread's work shares with its machinery is the only one set aside.
        d = _actionable(["xpcom/threads/MozPromise.h"])
        seed = _seed(_main_hang(_MAIN_JOINING, [_EXITED_SQLDB], _SQLDB_SPIN))
        orch._record_hang_awaited_work(d, seed)
        orch._apply_hang_wait_gate(d, seed)
        self.assertEqual(d.verdict.decision, Decision.actionable)

    def test_the_exited_shape_does_not_let_the_wait_through_on_a_shared_file(self):
        # `nsThread::Dispatch` (nsThread.cpp:702) is a WORK frame of 2073276's main thread and
        # `nsThread::Shutdown` (nsThread.cpp:921) is the wait: same file, so the file alone
        # vouches for nothing and the LINE decides.
        seed = _seed(_main_hang(_MAIN_JOINING, [_EXITED_SQLDB], _SQLDB_SPIN))
        nsthread = "xpcom/threads/nsThread.cpp"

        def gated(paths, lines=None):
            d = _actionable(paths, lines=lines)
            orch._record_hang_awaited_work(d, seed)
            orch._apply_hang_wait_gate(d, seed)
            return d

        d = gated([nsthread, "storage/mozStorageConnection.cpp"], {nsthread: 921})
        self.assertEqual(d.verdict.decision, Decision.abstain)
        self.assertIn("whose run loop has exited", d.verdict.abstain_reason)
        self.assertEqual(d.corroborations["hang_awaited_work"]["main"]["work_lines"][-1],
                         ["dom/clients/manager/ClientHandle.cpp", 65])
        self.assertIn([nsthread, 921],
                      d.corroborations["hang_awaited_work"]["main"]["machinery_lines"])
        # The same file cited AT THE WORK'S LINE stands: `Dispatch`, not `Shutdown`.
        self.assertEqual(gated([nsthread], {nsthread: 702}).verdict.decision, Decision.actionable)
        # A line nearer shutdown is gated; a line within the work radius passes. Distant or
        # missing lines remain ambiguous and are gated.
        self.assertEqual(gated([nsthread], {nsthread: 900}).verdict.decision, Decision.abstain)
        self.assertEqual(gated([nsthread], {nsthread: 650}).verdict.decision, Decision.actionable)
        self.assertEqual(gated([nsthread], {nsthread: 500}).verdict.decision, Decision.abstain)
        self.assertEqual(gated([nsthread], {nsthread: 1}).verdict.decision, Decision.abstain)
        self.assertEqual(gated([nsthread], {nsthread: 0}).verdict.decision, Decision.abstain)
        # A searchfox permalink carries its line in the fragment -- on its own, and beside a
        # `filename` whose `line` the model left at zero (the shape a `RefCitation` usually has).
        permalink = ("https://searchfox.org/firefox-release/rev/36f4/xpcom/threads/"
                     "nsThread.cpp#700-704")
        for citation in (
                {"kind": "searchfox", "symbol_id": "x", "repo": "mozilla-release",
                 "permalink": permalink},
                RefCitation(filename=nsthread, permalink=permalink)):
            d = _actionable([nsthread], {nsthread: 921})
            d.verdict = d.verdict.model_copy(update={"mechanism": Claim(
                statement="each resolution posts a native message", citations=[citation])})
            orch._record_hang_awaited_work(d, seed)
            orch._apply_hang_wait_gate(d, seed)
            self.assertEqual(d.verdict.decision, Decision.actionable)
            self.assertEqual(orch._citation_locations(d.verdict.mechanism), [(nsthread, 700)])
        # An explicit line wins over the fragment.
        self.assertEqual(orch._citation_locations(Claim(statement="s", citations=[
            RefCitation(filename=nsthread, line=921, permalink=permalink)])), [(nsthread, 921)])
        d = gated(["dom/clients/manager/ClientHandle.cpp"])
        self.assertEqual(d.verdict.decision, Decision.actionable)

    def test_the_origin_comes_from_the_main_threads_work_frame(self):
        raw = _main_hang(_MAIN_TEARDOWN, [_IDLE_POOL], _ASYNC_SPIN)
        row = {"node": "c0ffee000001abcdef", "author": "Necko Dev <necko@mozilla.com>",
               "desc": "Bug 1234567 - cache entry handles. r=x", "lineno": 47}
        with mock.patch("crashclouseau.inspector.get_path_node",
                        side_effect=lambda uri: (hang._frame_path(uri), "36f485dbc605")), \
                mock.patch.object(hang, "_annotate_line", return_value=row) as annotate:
            origin = hang.awaited_origin(raw, "release")
        self.assertEqual((origin["source"], origin["function"], origin["path"], origin["stackpos"]),
                         ("main", "mozilla::net::CacheEntryHandle::Release",
                          "netwerk/cache2/CacheEntry.cpp", 3))
        annotate.assert_called_once_with("netwerk/cache2/CacheEntry.cpp", "release",
                                         "36f485dbc605", 47)
        # Nothing to route by when the main thread is parked and the spinner names no thread.
        self.assertIsNone(hang.awaited_origin(_hang([_IDLE_POOL], spin=_ASYNC_SPIN), "release"))
        # The busy awaited thread still wins, and says so.
        with mock.patch("crashclouseau.inspector.get_path_node",
                        side_effect=lambda uri: (hang._frame_path(uri), "36f485dbc605")), \
                mock.patch.object(hang, "_annotate_line", return_value=row):
            origin = hang.awaited_origin(_hang([_IDLE_POOL, _SUGGEST]), "release")
        self.assertEqual(origin["source"], "awaited")


if __name__ == "__main__":
    unittest.main()
