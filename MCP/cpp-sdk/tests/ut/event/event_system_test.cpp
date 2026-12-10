/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#include <gtest/gtest.h>

#include "event/event_system.h"

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <exception>
#include <limits>
#include <mutex>
#include <vector>
#include <memory>
#include <thread>

namespace Mcp {
void SetEventLoopEntryHookForTest(void (*hook)());
}

using namespace std::chrono_literals;

namespace {

constexpr int SOCKET_PAIR_FD_COUNT = 2;
constexpr long BEFORE_INIT_TIMER_TIMEOUT_MS = 10;
constexpr long ONE_SHOT_TIMER_TIMEOUT_MS = 50;
constexpr int ONE_SHOT_WAIT_TIMEOUT_MS = 500;
constexpr int ONE_SHOT_GRACE_PERIOD_MS = 200;
constexpr long REPEAT_TIMER_TIMEOUT_MS = 30;
constexpr int REPEAT_EXPECTED_CALL_COUNT = 3;
constexpr int REPEAT_WAIT_TIMEOUT_MS = 1000;
constexpr int INVALID_EVENT_ID = 999999;
constexpr int SOCKET_POLL_ATTEMPTS = 100;
constexpr int SOCKET_POLL_SLEEP_MS = 10;
constexpr uint64_t FIRST_NOTIFY_INCREMENT = 3;
constexpr int NOTIFY_GAP_MS = 20;
constexpr int NOTIFY_WAIT_TIMEOUT_MS = 1000;
constexpr std::size_t EXPECTED_NOTIFY_VALUE_COUNT = 2;
constexpr int NOTIFIER_HEAD_START_MS = 20;
constexpr int CLOSE_NOTIFY_RETRY_ATTEMPTS = 100;
constexpr int EVENT_CALLBACK_POLL_ATTEMPTS = 100;
constexpr int EVENT_CALLBACK_POLL_SLEEP_MS = 10;
constexpr int CONCURRENT_STOP_THREAD_COUNT = 2;
constexpr int CONCURRENT_STOP_SETTLE_MS = 50;
constexpr uint64_t SINGLE_NOTIFY_INCREMENT = 1;
constexpr int DISPATCH_ENTRY_HOOK_WAIT_MS = 2000;
constexpr int DISPATCH_ENTRY_HOOK_POLL_MS = 1;
constexpr int STOP_JOIN_WAIT_ATTEMPTS = 300;
constexpr int STOP_JOIN_POLL_MS = 10;

struct ConcurrentStopBarrier {
    std::atomic<bool> inCallback{false};
    std::atomic<bool> releaseCallback{false};
    std::atomic<int> ready{0};
    std::atomic<int> finished{0};
    std::exception_ptr firstError;
    std::exception_ptr secondError;
};

void BlockCallbackUntilReleased(ConcurrentStopBarrier& barrier, Mcp::EventSystem& eventSystem, int fd)
{
    uint64_t value = 0;
    if (!eventSystem.ReadEventFd(fd, value)) {
        return;
    }
    barrier.inCallback.store(true);
    while (!barrier.releaseCallback.load()) {
        std::this_thread::sleep_for(std::chrono::milliseconds(EVENT_CALLBACK_POLL_SLEEP_MS));
    }
}

void StopAndRecord(Mcp::EventSystem& eventSystem, ConcurrentStopBarrier& barrier, std::exception_ptr& error)
{
    barrier.ready.fetch_add(1);
    while (barrier.ready.load() < CONCURRENT_STOP_THREAD_COUNT) {
        std::this_thread::yield();
    }
    try {
        eventSystem.Stop(false);
    } catch (...) {
        error = std::current_exception();
    }
    barrier.finished.fetch_add(1);
}

// Parks the loop thread after it has published loopThreadId and passed the
// running_ check, until Stop has issued a loopbreak. Returning then enters
// dispatch, which clears that break.
struct DispatchEntryGate {
    std::atomic<bool> entered{false};
    std::atomic<bool> sawBreak{false};
    event_base* base{nullptr};
};

DispatchEntryGate& DispatchGate()
{
    static DispatchEntryGate gate;
    return gate;
}

void ResetDispatchGate()
{
    DispatchEntryGate& gate = DispatchGate();
    gate.entered.store(false);
    gate.sawBreak.store(false);
    gate.base = nullptr;
}

void WaitInDispatchEntryWindow()
{
    DispatchEntryGate& gate = DispatchGate();
    gate.entered.store(true);
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::milliseconds(DISPATCH_ENTRY_HOOK_WAIT_MS);
    while (std::chrono::steady_clock::now() < deadline) {
        if (gate.base != nullptr && event_base_got_break(gate.base) != 0) {
            gate.sawBreak.store(true);
            return;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(DISPATCH_ENTRY_HOOK_POLL_MS));
    }
}

bool WaitUntilFlag(const std::atomic<bool>& flag, int attempts, int sleepMs)
{
    for (int attempt = 0; attempt < attempts; ++attempt) {
        if (flag.load()) {
            return true;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(sleepMs));
    }
    return flag.load();
}

void StopFalseAndRecord(Mcp::EventSystem& eventSystem, std::atomic<bool>& stopped, std::exception_ptr& error)
{
    try {
        eventSystem.Stop(false);
    } catch (...) {
        error = std::current_exception();
    }
    stopped.store(true);
}

}

TEST(EventSystemTest, InitAndGetEventBase)
{
    Mcp::EventSystem es;
    ASSERT_TRUE(es.Init());
    ASSERT_NE(es.GetEventBase(), nullptr);
}

TEST(EventSystemTest, AddEventBeforeInit)
{
    Mcp::EventSystem es;
    std::atomic<int> called{0};
    auto cb = [&called](int, short, auto*) { called.fetch_add(1); };

    // addTimer requires init first -> should fail when not initialized
    int id = es.AddTimer(BEFORE_INIT_TIMER_TIMEOUT_MS, cb, nullptr, false);
    EXPECT_EQ(id, -1);

    // addEvent also fails when not initialized
    id = es.AddEvent(-1, Mcp::EventType::TIMEOUT, cb, nullptr, BEFORE_INIT_TIMER_TIMEOUT_MS);
    EXPECT_EQ(id, -1);
}

TEST(EventSystemTest, AddTimerOneShot)
{
    Mcp::EventSystem es;
    ASSERT_TRUE(es.Init());

    std::mutex m;
    std::condition_variable cv;
    std::atomic<int> calls{0};

    auto cb = [&calls, &cv](int, short, auto*) {
        calls.fetch_add(1);
        cv.notify_one();
    };

    int id = es.AddTimer(ONE_SHOT_TIMER_TIMEOUT_MS, cb, nullptr, false);
    ASSERT_GT(id, 0);

    es.Start(true);

    {
        std::unique_lock<std::mutex> lk(m);
        EXPECT_TRUE(cv.wait_for(lk, std::chrono::milliseconds(ONE_SHOT_WAIT_TIMEOUT_MS), [&calls]() {
            return calls.load() >= 1;
        }));
    }

    // allow small grace period to ensure it does not fire again
    std::this_thread::sleep_for(std::chrono::milliseconds(ONE_SHOT_GRACE_PERIOD_MS));
    EXPECT_EQ(calls.load(), 1);

    EXPECT_FALSE(es.RemoveEvent(id));

    es.Stop();
}

TEST(EventSystemTest, AddTimerRepeatAndRemove)
{
    Mcp::EventSystem es;
    ASSERT_TRUE(es.Init());

    std::mutex m;
    std::condition_variable cv;
    std::atomic<int> calls{0};

    auto cb = [&calls, &cv](int, short, auto*) {
        int c = calls.fetch_add(1) + 1;
        if (c >= REPEAT_EXPECTED_CALL_COUNT) {
            cv.notify_one();
        }
    };

    int id = es.AddTimer(REPEAT_TIMER_TIMEOUT_MS, cb, nullptr, true);
    ASSERT_GT(id, 0);

    es.Start(true);

    {
        std::unique_lock<std::mutex> lk(m);
        EXPECT_TRUE(cv.wait_for(lk, std::chrono::milliseconds(REPEAT_WAIT_TIMEOUT_MS), [&calls]() {
            return calls.load() >= REPEAT_EXPECTED_CALL_COUNT;
        }));
    }

    EXPECT_TRUE(es.RemoveEvent(id));

    int after = calls.load();
    std::this_thread::sleep_for(std::chrono::milliseconds(ONE_SHOT_GRACE_PERIOD_MS));

    EXPECT_EQ(after, calls.load());

    es.Stop();
}

TEST(EventSystemTest, InvalidArgs)
{
    Mcp::EventSystem es;
    ASSERT_TRUE(es.Init());

    std::atomic<int> called{0};
    auto cb = [&called](int, short, auto*) { called.fetch_add(1); };

    int id = es.AddEvent(-1, static_cast<Mcp::EventType>(0), cb, nullptr, BEFORE_INIT_TIMER_TIMEOUT_MS);
    EXPECT_EQ(id, -1);

    id = es.AddEvent(-1, Mcp::EventType::TIMEOUT, nullptr, nullptr, BEFORE_INIT_TIMER_TIMEOUT_MS);
    EXPECT_EQ(id, -1);

    id = es.AddTimer(0, cb, nullptr, false);
    EXPECT_EQ(id, -1);

    EXPECT_FALSE(es.RemoveEvent(INVALID_EVENT_ID));
}

TEST(EventSystemIOTest, ReadEventTriggeredFromSocketpair)
{
    int sv[SOCKET_PAIR_FD_COUNT];
    ASSERT_EQ(0, socketpair(AF_UNIX, SOCK_STREAM, 0, sv));
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());
    std::atomic<bool> called{false};
    int eventId = es.AddEvent(sv[0],
        Mcp::EventType::READ,
        [&called](int, short, auto*) {
            called.store(true);
        },
        nullptr);
    ASSERT_NE(-1, eventId);

    es.Start(true);

    const char payload[] = "x";
    ssize_t n = write(sv[1], payload, sizeof(payload));
    ASSERT_GT(n, 0);

    for (int i = 0; i < SOCKET_POLL_ATTEMPTS && !called.load(); ++i) {
        std::this_thread::sleep_for(std::chrono::milliseconds(SOCKET_POLL_SLEEP_MS));
    }
    ASSERT_TRUE(called.load());

    es.RemoveEvent(eventId);
    es.Stop();
    close(sv[0]);
    close(sv[1]);
}

TEST(EventSystemTest, StartStopIdempotent)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());

    es.Start(true);
    es.Start(true);

    es.Stop();
    es.Stop();
}

TEST(EventSystemTest, EventFdCreateNotifyReadClose)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());

    std::mutex m;
    std::condition_variable cv;
    std::shared_ptr<std::vector<uint64_t>> values = std::make_shared<std::vector<uint64_t>>();
    std::atomic<int> calls{0};

    auto cb = [&es, values, &m, &cv, &calls](int fd, short, auto*) {
        uint64_t v = 0;
        if (es.ReadEventFd(fd, v)) {
            {
                std::lock_guard<std::mutex> lk(m);
                values->push_back(v);
            }
            calls.fetch_add(1);
            cv.notify_one();
        }
    };

    int notifyEventId = es.CreateNotifyEventId(cb, nullptr, true);
    ASSERT_GT(notifyEventId, 0);

    es.Start(true);

    ASSERT_TRUE(es.NotifyEventId(notifyEventId, FIRST_NOTIFY_INCREMENT));
    std::this_thread::sleep_for(std::chrono::milliseconds(NOTIFY_GAP_MS));
    ASSERT_TRUE(es.NotifyEventId(notifyEventId, 1));

    {
        std::unique_lock<std::mutex> lk(m);
        EXPECT_TRUE(cv.wait_for(lk, std::chrono::milliseconds(NOTIFY_WAIT_TIMEOUT_MS), [&calls]() {
            return calls.load() >= static_cast<int>(EXPECTED_NOTIFY_VALUE_COUNT);
        }));
    }

    {
        std::lock_guard<std::mutex> lk(m);
        ASSERT_GE(values->size(), EXPECTED_NOTIFY_VALUE_COUNT);
        EXPECT_EQ(values->at(0), FIRST_NOTIFY_INCREMENT);
        EXPECT_EQ(values->at(1), 1u);
    }

    // cleanup
    EXPECT_TRUE(es.CloseNotifyEventId(notifyEventId));
    es.Stop();
}

TEST(EventSystemTest, NotifyEventIdCoalescesIntoOneWakeup)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());

    constexpr uint64_t kNotifyCount = 10;
    std::mutex m;
    std::condition_variable cv;
    std::vector<uint64_t> values;
    std::atomic<int> calls{0};

    auto cb = [&es, &m, &cv, &values, &calls](int fd, short, auto*) {
        uint64_t v = 0;
        while (es.ReadEventFd(fd, v)) {
            std::lock_guard<std::mutex> lk(m);
            values.push_back(v);
        }
        calls.fetch_add(1);
        cv.notify_all();
    };
    int notifyEventId = es.CreateNotifyEventId(cb, nullptr, true);
    ASSERT_GT(notifyEventId, 0);

    // Ten notifications must coalesce into one accumulated wakeup.
    for (uint64_t i = 0; i < kNotifyCount; ++i) {
        ASSERT_TRUE(es.NotifyEventId(notifyEventId, 1));
    }
    es.Start(true);

    {
        std::unique_lock<std::mutex> lk(m);
        ASSERT_TRUE(cv.wait_for(lk, std::chrono::milliseconds(NOTIFY_WAIT_TIMEOUT_MS),
            [&calls]() { return calls.load() >= 1; }));
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(NOTIFY_GAP_MS));
    EXPECT_EQ(calls.load(), 1);
    {
        std::lock_guard<std::mutex> lk(m);
        ASSERT_EQ(values.size(), 1u);
        EXPECT_EQ(values[0], kNotifyCount);
    }

    EXPECT_TRUE(es.CloseNotifyEventId(notifyEventId));
    es.Stop();
}

TEST(EventSystemTest, NotifyEventIdZeroIncrementDoesNotWake)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());

    std::atomic<int> calls{0};
    int notifyEventId = es.CreateNotifyEventId(
        [&calls](int, short, auto*) { calls.fetch_add(1); }, nullptr, true);
    ASSERT_GT(notifyEventId, 0);

    // eventfd parity: succeeds without becoming readable.
    EXPECT_TRUE(es.NotifyEventId(notifyEventId, 0));
    es.Start(true);
    std::this_thread::sleep_for(std::chrono::milliseconds(ONE_SHOT_GRACE_PERIOD_MS));
    EXPECT_EQ(calls.load(), 0);

    EXPECT_TRUE(es.CloseNotifyEventId(notifyEventId));
    es.Stop();
}

TEST(EventSystemTest, NotifyEventIdMaxIncrementRejected)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());

    std::mutex m;
    std::condition_variable cv;
    std::vector<uint64_t> values;
    std::atomic<int> calls{0};

    auto cb = [&es, &m, &cv, &values, &calls](int fd, short, auto*) {
        uint64_t v = 0;
        while (es.ReadEventFd(fd, v)) {
            std::lock_guard<std::mutex> lk(m);
            values.push_back(v);
        }
        calls.fetch_add(1);
        cv.notify_all();
    };
    int notifyEventId = es.CreateNotifyEventId(cb, nullptr, true);
    ASSERT_GT(notifyEventId, 0);

    ASSERT_TRUE(es.NotifyEventId(notifyEventId, 1));
    // eventfd rejects increments above 0xFFFFFFFFFFFFFFFE; the committed
    // count must remain untouched.
    EXPECT_FALSE(es.NotifyEventId(notifyEventId, std::numeric_limits<uint64_t>::max()));
    es.Start(true);

    {
        std::unique_lock<std::mutex> lk(m);
        ASSERT_TRUE(cv.wait_for(lk, std::chrono::milliseconds(NOTIFY_WAIT_TIMEOUT_MS),
            [&calls]() { return calls.load() >= 1; }));
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(NOTIFY_GAP_MS));
    EXPECT_EQ(calls.load(), 1);
    {
        std::lock_guard<std::mutex> lk(m);
        ASSERT_EQ(values.size(), 1u);
        EXPECT_EQ(values[0], 1u);
    }

    EXPECT_TRUE(es.CloseNotifyEventId(notifyEventId));
    es.Stop();
}

TEST(EventSystemTest, NotifyAndCloseNotifyEventIdConcurrentStress)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());

    std::atomic<int> callbackCalls{0};
    std::atomic<bool> stop{false};

    auto cb = [&es, &callbackCalls](int fd, short, auto*) {
        // Drain eventfd so writers don't hit EAGAIN.
        uint64_t v = 0;
        while (es.ReadEventFd(fd, v)) {
        }
        callbackCalls.fetch_add(1, std::memory_order_relaxed);
    };

    int notifyEventId = es.CreateNotifyEventId(cb, nullptr, true);
    ASSERT_GT(notifyEventId, 0);

    es.Start(true);

    std::atomic<int> notifyOk{0};
    std::atomic<int> notifyFail{0};

    std::thread notifier([&es, &notifyOk, &notifyFail, &stop, notifyEventId]() {
        // Tight loop to increase the chance of racing with Close.
        while (!stop.load(std::memory_order_acquire)) {
            if (es.NotifyEventId(notifyEventId)) {
                notifyOk.fetch_add(1, std::memory_order_relaxed);
            } else {
                notifyFail.fetch_add(1, std::memory_order_relaxed);
                std::this_thread::yield();
            }
        }
    });

    // Give the notifier a brief head start.
    std::this_thread::sleep_for(std::chrono::milliseconds(NOTIFIER_HEAD_START_MS));

    // Close concurrently.
    EXPECT_TRUE(es.CloseNotifyEventId(notifyEventId));

    // After close, Notify should eventually fail.
    for (int i = 0; i < CLOSE_NOTIFY_RETRY_ATTEMPTS; ++i) {
        if (!es.NotifyEventId(notifyEventId)) {
            break;
        }
        std::this_thread::sleep_for(1ms);
    }
    EXPECT_FALSE(es.NotifyEventId(notifyEventId));
    stop.store(true, std::memory_order_release);
    if (notifier.joinable()) {
        notifier.join();
    }

    es.Stop();

    // Sanity: we should have had at least some successful notifies before close.
    EXPECT_GT(notifyOk.load(), 0);
}

// Two Stop(false) calls must not both join eventThread. The callback holds the
// loop thread so both callers are inside Stop at the same time.
TEST(EventSystemTest, ConcurrentStopFalseHasSingleJoiner)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());

    auto barrier = std::make_shared<ConcurrentStopBarrier>();
    Mcp::EventSystem* eventSystem = &es;
    int eventId = es.CreateNotifyEventId(
        [barrier, eventSystem](int fd, short, auto*) {
            BlockCallbackUntilReleased(*barrier, *eventSystem, fd);
        },
        nullptr,
        true);
    ASSERT_GT(eventId, 0);
    ASSERT_TRUE(es.NotifyEventId(eventId, SINGLE_NOTIFY_INCREMENT));
    es.Start(true);

    for (int attempt = 0; attempt < EVENT_CALLBACK_POLL_ATTEMPTS && !barrier->inCallback.load(); ++attempt) {
        std::this_thread::sleep_for(std::chrono::milliseconds(EVENT_CALLBACK_POLL_SLEEP_MS));
    }
    ASSERT_TRUE(barrier->inCallback.load());

    std::thread first(StopAndRecord, std::ref(es), std::ref(*barrier), std::ref(barrier->firstError));
    std::thread second(StopAndRecord, std::ref(es), std::ref(*barrier), std::ref(barrier->secondError));

    while (barrier->ready.load() < CONCURRENT_STOP_THREAD_COUNT) {
        std::this_thread::yield();
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(CONCURRENT_STOP_SETTLE_MS));
    EXPECT_EQ(barrier->finished.load(), 0);

    barrier->releaseCallback.store(true);
    first.join();
    second.join();
    EXPECT_EQ(barrier->finished.load(), CONCURRENT_STOP_THREAD_COUNT);
    if (barrier->firstError != nullptr) {
        std::rethrow_exception(barrier->firstError);
    }
    if (barrier->secondError != nullptr) {
        std::rethrow_exception(barrier->secondError);
    }

    // The previous eventThread was joined, so a new loop can start and stop.
    EXPECT_NO_THROW(es.Start(true));
    EXPECT_NO_THROW(es.Stop(false));
}

TEST(EventSystemTest, StopFromEventThreadDoesNotJoinSelf)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());

    auto stoppedOnLoop = std::make_shared<std::atomic<bool>>(false);
    Mcp::EventSystem* eventSystem = &es;
    int eventId = es.CreateNotifyEventId(
        [stoppedOnLoop, eventSystem](int fd, short, auto*) {
            uint64_t value = 0;
            static_cast<void>(eventSystem->ReadEventFd(fd, value));
            eventSystem->Stop(false);
            stoppedOnLoop->store(true);
        },
        nullptr,
        true);
    ASSERT_GT(eventId, 0);
    ASSERT_TRUE(es.NotifyEventId(eventId, SINGLE_NOTIFY_INCREMENT));
    es.Start(true);

    for (int attempt = 0; attempt < EVENT_CALLBACK_POLL_ATTEMPTS && !stoppedOnLoop->load(); ++attempt) {
        std::this_thread::sleep_for(std::chrono::milliseconds(EVENT_CALLBACK_POLL_SLEEP_MS));
    }
    ASSERT_TRUE(stoppedOnLoop->load());
    EXPECT_NO_THROW(es.Stop(false));
}

// The loop thread is past the running_ check and not yet in dispatch when the
// first loopbreak lands. libevent clears that flag on entry. A persistent
// event keeps the loop from exiting on its own, so Stop must break again.
TEST(EventSystemTest, StopFalseRetriesLoopBreakAcrossDispatchEntry)
{
    Mcp::EventSystem es(true);
    ASSERT_TRUE(es.Init());
    const int eventId = es.CreateNotifyEventId([](int, short, auto*) {}, nullptr, true);
    ASSERT_GT(eventId, 0);

    ResetDispatchGate();
    DispatchEntryGate& gate = DispatchGate();
    gate.base = es.GetEventBase();
    Mcp::SetEventLoopEntryHookForTest(&WaitInDispatchEntryWindow);
    struct HookReset {
        ~HookReset()
        {
            Mcp::SetEventLoopEntryHookForTest(nullptr);
        }
    } reset;

    es.Start(true);
    ASSERT_TRUE(WaitUntilFlag(gate.entered, EVENT_CALLBACK_POLL_ATTEMPTS, EVENT_CALLBACK_POLL_SLEEP_MS));

    std::atomic<bool> stopped{false};
    std::exception_ptr error;
    std::thread stopper(StopFalseAndRecord, std::ref(es), std::ref(stopped), std::ref(error));
    const bool finished = WaitUntilFlag(stopped, STOP_JOIN_WAIT_ATTEMPTS, STOP_JOIN_POLL_MS);
    if (!finished) {
        event_base_loopbreak(es.GetEventBase());
    }
    stopper.join();

    EXPECT_TRUE(finished);
    EXPECT_TRUE(gate.sawBreak.load());
    if (error != nullptr) {
        std::rethrow_exception(error);
    }

    Mcp::SetEventLoopEntryHookForTest(nullptr);
    EXPECT_NO_THROW(es.Start(true));
    EXPECT_NO_THROW(es.Stop(false));
}