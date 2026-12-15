/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#include "event_system.h"

#include <event2/util.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstring>
#include <memory>
#include <mutex>
#include <thread>
#include <type_traits>
#include <unordered_map>
#include <utility>

#include "mcp_log.h"
#include "shared/thread_utils.h"
#include "platform_compat.h"

namespace Mcp {

using EventMask = std::underlying_type_t<EventType>;

constexpr long MS_PER_SECOND = 1000;
constexpr long US_PER_MS = 1000;
// Stop(false) repeats loopbreak until the loop thread clears loopThreadId.
// The gap is the window where libevent clears a break issued before dispatch.
constexpr int LOOPBREAK_RETRY_INTERVAL_MS = 2;
constexpr int LOOPBREAK_RETRY_BUDGET_MS = 2000;

namespace {
using LoopEntryHook = void (*)();
std::atomic<LoopEntryHook> loopEntryHook{nullptr};

void InvokeLoopEntryHook()
{
    const LoopEntryHook hook = loopEntryHook.load(std::memory_order_acquire);
    if (hook == nullptr) {
        return;
    }
    hook();
}
} // namespace

// Test seam. Production leaves the hook null. The unit test parks the loop
// thread after the running_ check and before event_base_dispatch.
void SetEventLoopEntryHookForTest(void (*hook)())
{
    loopEntryHook.store(hook, std::memory_order_release);
}

// Translate the internal EventType bitmask into libevent flags.
short ToLibeventFlags(EventType events)
{
    const EventMask mask = static_cast<EventMask>(events);
    short flags = 0;

    if ((static_cast<uint32_t>(mask) & static_cast<EventMask>(EventType::READ)) != 0) {
        flags |= EV_READ;
    }
    if ((static_cast<uint32_t>(mask) & static_cast<EventMask>(EventType::WRITE)) != 0) {
        flags |= EV_WRITE;
    }
    if ((static_cast<uint32_t>(mask) & static_cast<EventMask>(EventType::TIMEOUT)) != 0) {
        flags |= EV_TIMEOUT;
    }
    if ((static_cast<uint32_t>(mask) & static_cast<EventMask>(EventType::SIGNAL)) != 0) {
        flags |= EV_SIGNAL;
    }

    // Persist by default for I/O and signal watchers (backward compatible),
    // and also honor explicit PERSIST for any event (notably timers).
    const bool hasIoOrSignal = (static_cast<unsigned>(flags) &
        static_cast<unsigned>(EV_READ | EV_WRITE | EV_SIGNAL)) != 0u;
    const bool hasPersist = (static_cast<uint32_t>(mask) & static_cast<uint32_t>(EventType::PERSIST)) != 0u;

    if (hasIoOrSignal || hasPersist) {
        flags |= EV_PERSIST;
    }
    
    return flags;
}

std::once_flag& ThreadInitOnceFlag()
{
    static std::once_flag flag;
    return flag;
}

void EnsureLibeventThreadSupport()
{
    std::call_once(ThreadInitOnceFlag(), []() { evthread_use_pthreads(); });
}

// Convert a timeout in milliseconds to timeval.
// Returns pointer to tv when timeoutMs > 0, otherwise nullptr.
const timeval* ToTimeval(long timeoutMs, timeval& tv)
{
    if (timeoutMs <= 0) {
        return nullptr;
    }

    tv.tv_sec = timeoutMs / MS_PER_SECOND;
    tv.tv_usec = static_cast<long>((timeoutMs % MS_PER_SECOND) * US_PER_MS);
    return &tv;
}

// Owns eventThread. shared_ptr keeps the mutex alive until every Stop/Start
// that already entered Join has returned, even if another caller destroys
// EventSystem after its own Stop returns.
struct EventThreadControl {
    std::mutex mutex;
    std::condition_variable joinCv;
    bool joinInProgress{false};
    std::thread thread;
    std::atomic<std::thread::id> loopThreadId{};
};

bool IsLoopThread(const EventThreadControl& control)
{
    return control.loopThreadId.load() == std::this_thread::get_id();
}

// First caller moves eventThread out and becomes the only joiner.
// Later callers wait until that join() finishes, then see an empty slot.
std::thread TakeEventThreadForJoin(const std::shared_ptr<EventThreadControl>& control)
{
    if (control == nullptr || IsLoopThread(*control)) {
        return {};
    }

    std::unique_lock<std::mutex> lock(control->mutex);
    if (control->thread.joinable() && control->thread.get_id() == std::this_thread::get_id()) {
        return {};
    }
    while (control->joinInProgress) {
        control->joinCv.wait(lock);
    }
    if (!control->thread.joinable() || control->thread.get_id() == std::this_thread::get_id()) {
        return {};
    }

    control->joinInProgress = true;
    return std::move(control->thread);
}

// A break issued after the running_ check and before event_base_dispatch is
// cleared on loop entry. Keep signalling while loopThreadId is still published.
void BreakLoopUntilThreadExits(event_base* base, const std::shared_ptr<EventThreadControl>& control)
{
    if (base == nullptr || control == nullptr) {
        return;
    }
    const auto self = std::this_thread::get_id();
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::milliseconds(LOOPBREAK_RETRY_BUDGET_MS);
    while (std::chrono::steady_clock::now() < deadline) {
        const auto loopId = control->loopThreadId.load();
        if (loopId == std::thread::id{} || loopId == self) {
            return;
        }
        event_base_loopbreak(base);
        std::this_thread::sleep_for(std::chrono::milliseconds(LOOPBREAK_RETRY_INTERVAL_MS));
    }
}

void JoinClaimedThread(const std::shared_ptr<EventThreadControl>& control, std::thread worker, event_base* base)
{
    if (!worker.joinable()) {
        return;
    }
    // Whoever joins (Stop or a later Start) must wake a loop that missed the first break.
    BreakLoopUntilThreadExits(base, control);
    try {
        worker.join();
    } catch (...) {
        // The claim is released on the throwing path too, so later Stop/Start callers do not wait forever.
        if (control != nullptr) {
            std::lock_guard<std::mutex> lock(control->mutex);
            control->joinInProgress = false;
            control->joinCv.notify_all();
        }
        throw;
    }
    if (control != nullptr) {
        std::lock_guard<std::mutex> lock(control->mutex);
        control->joinInProgress = false;
        control->joinCv.notify_all();
    }
}

struct EventSystem::Impl {
    struct EventData {
        int id{0};
        int fd{0};
        EventCallback callback;
        void* userArg{nullptr};
        EventSystem* owner{nullptr};
        std::unique_ptr<event, decltype(&event_free)> handle{nullptr, &event_free};
        short flags{0};
        bool persistent{false};
        Platform::NotifyChannel notifyChannel;

        static void eventCallbackAdapter(evutil_socket_t eventFd, short events, void* arg)
        {
            auto* data = static_cast<EventSystem::Impl::EventData*>(arg);
            if (data == nullptr) {
                MCP_LOG(MCP_LOG_LEVEL_ERROR, "EventSystem callback: data is null");
                return;
            }

            int savedId = data->id;
            bool savedPersistent = data->persistent;
            EventSystem* eventOwner = data->owner;

            if (data->callback != nullptr) {
                data->callback(static_cast<int>(eventFd), events, data->userArg);
            }

            if (!savedPersistent && eventOwner != nullptr) {
                MCP_LOG(MCP_LOG_LEVEL_DEBUG,
                        std::string("EventSystem::eventCallbackAdapter: removing non-persistent event, eventId=") +
                            std::to_string(savedId));
                eventOwner->RemoveEvent(savedId);
            }
        }
    };

    explicit Impl(bool threadEnabled) : enableThreadSupport(threadEnabled)
    {
    }

    ~Impl();

    bool enableThreadSupport{false};
    std::atomic<int> nextEventId{1};
    std::unordered_map<int, std::unique_ptr<EventData>> events;
    // Notify-channel events indexed by their registered read fd (guarded by the
    // EventSystem mutex). Keeps ReadEventFd O(1) without exposing raw pointers.
    std::unordered_map<int, EventData*> notifyEventsByFd;
    std::shared_ptr<EventThreadControl> threadControl = std::make_shared<EventThreadControl>();
};

EventSystem::Impl::~Impl()
{
    if (threadControl == nullptr) {
        return;
    }
    // The loop thread cannot join itself. Destroying EventSystem on that thread
    // is already forbidden: Stop() leaves the thread for another caller.
    // Stop() already retried loopbreak and joined. Do not touch the freed base here.
    JoinClaimedThread(threadControl, TakeEventThreadForJoin(threadControl), nullptr);
}

EventSystem::EventSystem(bool enableThreadSupport, int eventThreadIndex)
    : impl_(std::make_unique<Impl>(enableThreadSupport)), eventThreadIndex_(eventThreadIndex)
{
}

EventSystem::~EventSystem()
{
    Stop();

    std::unordered_map<int, std::unique_ptr<Impl::EventData>> events;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        events.swap(impl_->events);
        impl_->notifyEventsByFd.clear();
    }

    for (auto& entry : events) {
        if (entry.second != nullptr && entry.second->handle != nullptr) {
            event_del(entry.second->handle.get());
            entry.second->handle.reset();
        }
        // Only fds created by CreateNotifyEventId are owned here. Fds passed to
        // AddEvent stay owned by their callers and must never be closed by us.
        if (entry.second != nullptr) {
            Platform::CloseNotifyChannel(entry.second->notifyChannel);
        }
    }

    if (event_base_ != nullptr) {
        event_base_free(event_base_);
        event_base_ = nullptr;
        MCP_LOG(MCP_LOG_LEVEL_DEBUG, "EventSystem destroyed");
    }
}

bool EventSystem::Init()
{
    std::lock_guard<std::mutex> lock(mutex_);

    if (event_base_ != nullptr) {
        return true;
    }

    if (impl_->enableThreadSupport) {
        EnsureLibeventThreadSupport();
    }

    event_base_ = event_base_new();
    return event_base_ != nullptr;
}

int EventSystem::ToEventFd(int eventId)
{
    std::lock_guard<std::mutex> lock(mutex_);
    auto it = impl_->events.find(eventId);
    if (it == impl_->events.end()) {
        return -1;
    }
    return it->second->fd;
}

int EventSystem::AddEvent(int fd, EventType events, EventCallback callback, void* arg, long timeoutMs)
{
    if (event_base_ == nullptr) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "EventSystem not initialized");
        return -1;
    }
    const short flags = ToLibeventFlags(events);
    if (flags == 0 || callback == nullptr) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "Invalid event flags or callback");
        return -1;
    }

    auto data = std::make_unique<Impl::EventData>();
    data->id = impl_->nextEventId.fetch_add(1);
    data->fd = fd;
    data->callback = std::move(callback);
    data->userArg = arg;
    data->owner = this;
    data->flags = flags;
    data->persistent = (flags & EV_PERSIST) != 0;

    event* ev = event_new(event_base_, fd, flags, &Impl::EventData::eventCallbackAdapter, data.get());
    if (ev == nullptr) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Failed to create event for fd=") + std::to_string(fd));
        return -1;
    }

    data->handle.reset(ev);

    const int assignedId = data->id;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        impl_->events.emplace(assignedId, std::move(data));
    }

    timeval tv{};
    if (event_add(ev, ToTimeval(timeoutMs, tv)) != 0) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Failed to add event for fd=") + std::to_string(fd));
        std::lock_guard<std::mutex> lock(mutex_);
        auto it = impl_->events.find(assignedId);
        if (it != impl_->events.end()) {
            if (it->second != nullptr && it->second->handle != nullptr) {
                it->second->handle.reset();
            }
            impl_->events.erase(it);
        }
        return -1;
    }

    return assignedId;
}

int EventSystem::AddTimer(long timeoutMs, EventCallback callback, void* arg, bool repeat)
{
    if (timeoutMs <= 0) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR,
                std::string("Invalid timer timeout: ") + std::to_string(timeoutMs) + "ms");
        return -1;
    }

    EventType type = EventType::TIMEOUT;
    if (repeat) {
        type = static_cast<EventType>(static_cast<int>(type) | static_cast<int>(EventType::PERSIST));
    }
    // For pure timer, fd = -1 per libevent convention.
    return AddEvent(-1, type, std::move(callback), arg, timeoutMs);
}

int EventSystem::CreateNotifyEventId(EventCallback callback, void* arg, bool persist)
{
    if (event_base_ == nullptr) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "The event system is not initialized.");
        return -1;
    }

    Platform::NotifyChannel channel;
    if (Platform::CreateNotifyChannel(channel) != 0) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "Create notify channel failed.");
        return -1;
    }

    // Register the read end for read events. Make it persistent by default unless caller says otherwise.
    EventType type = EventType::READ;
    if (persist) {
        type = static_cast<EventType>(static_cast<int>(type) | static_cast<int>(EventType::PERSIST));
    }

    int eventId = AddEvent(channel.readFd, type, std::move(callback), arg, 0);
    if (eventId < 0) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "Failed to add notify fd to the event system.");
        Platform::CloseNotifyChannel(channel);
        return -1;
    }

    {
        std::lock_guard<std::mutex> lock(mutex_);
        auto it = impl_->events.find(eventId);
        if (it != impl_->events.end() && it->second != nullptr) {
            it->second->notifyChannel.readFd = channel.readFd;
            it->second->notifyChannel.writeFd = channel.writeFd;
            impl_->notifyEventsByFd[channel.readFd] = it->second.get();
        }
    }

    return eventId;
}

bool EventSystem::NotifyEventId(int eventId, uint64_t increment)
{
#if defined(__linux__)
    // Baseline: resolve the fd under the mutex, write outside it.
    int eventFd = -1;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        auto it = impl_->events.find(eventId);
        if (it == impl_->events.end() || it->second == nullptr) {
            MCP_LOG(MCP_LOG_LEVEL_ERROR, "The eventId not found.");
            return false;
        }
        eventFd = it->second->fd;
    }
    return Platform::WriteChannelFdRaw(eventFd, increment);
#else
    // macOS: the channel may be closed concurrently, so write under the lock.
    std::lock_guard<std::mutex> lock(mutex_);
    auto it = impl_->events.find(eventId);
    if (it == impl_->events.end() || it->second == nullptr) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "The eventId not found.");
        return false;
    }

    return Platform::NotifyChannelNotify(it->second->notifyChannel, increment);
#endif
}

bool EventSystem::ReadEventFd(int fd, uint64_t& outValue)
{
#if defined(__linux__)
    // Baseline: plain eventfd read without the lock or a map lookup.
    return Platform::ReadChannelFdRaw(fd, outValue);
#else
    // Keep the lookup and the read inside the lock: no raw EventData pointer
    // escapes the critical section, so a concurrent RemoveEvent/destruction
    // cannot invalidate it.
    std::lock_guard<std::mutex> lock(mutex_);
    auto it = impl_->notifyEventsByFd.find(fd);
    if (it != impl_->notifyEventsByFd.end() && it->second != nullptr) {
        return Platform::NotifyChannelRead(it->second->notifyChannel, fd, outValue);
    }

    return Platform::ReadChannelFdRaw(fd, outValue);
#endif
}

bool EventSystem::CloseNotifyEventId(int eventId)
{
    if (eventId < 0) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "The eventId is invalid.");
        return false;
    }

    return RemoveEventInternal(eventId, true);
}

bool EventSystem::RemoveEvent(int eventId)
{
    return RemoveEventInternal(eventId, false);
}

bool EventSystem::RemoveEventInternal(int eventId, bool closeFd)
{
    std::unique_ptr<Impl::EventData> data;
    {
        // Remove from map first so concurrent Notify fails immediately.
        std::lock_guard<std::mutex> lock(mutex_);
        auto it = impl_->events.find(eventId);
        if (it == impl_->events.end()) {
            MCP_LOG(MCP_LOG_LEVEL_ERROR, "The eventId not found.");
            return false;
        }
        data = std::move(it->second);
        impl_->events.erase(it);
        if (data != nullptr && data->notifyChannel.readFd >= 0) {
            impl_->notifyEventsByFd.erase(data->fd);
        }
    }

    if (data != nullptr && data->handle != nullptr) {
        event_del(data->handle.get());
        data->handle.reset();
    }

    if (closeFd && data != nullptr) {
        if (data->notifyChannel.readFd >= 0) {
            Platform::CloseNotifyChannel(data->notifyChannel);
            data->fd = -1;
        } else if (data->fd >= 0) {
            ::close(data->fd);
        }
    }

    return true;
}

void EventSystem::Start(bool runInBackground)
{
    if (event_base_ == nullptr) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "The event system is not initialized.");
        return;
    }

    bool expected = false;
    if (!running_.compare_exchange_strong(expected, true)) {
        return; // already running
    }

    if (!runInBackground) {
        event_base_dispatch(event_base_);
        running_.store(false);
        return;
    }

    StartBackgroundLoop();
}

void EventSystem::RunEventLoop()
{
    std::shared_ptr<EventThreadControl> control = impl_->threadControl;
    control->loopThreadId.store(std::this_thread::get_id());
    // Stop may have cleared running_ and called loopbreak before this thread
    // reached event_base_dispatch. libevent drops that flag on loop entry, so
    // exit here and let the waiting joiner return instead of blocking forever.
    if (!running_.load()) {
        control->loopThreadId.store(std::thread::id{});
        return;
    }

    // The hook sits in the window Stop must cover: id is published, dispatch has not started.
    InvokeLoopEntryHook();
    SetCurrentThreadName("MCP-Event-" + std::to_string(eventThreadIndex_));
    event_base_dispatch(event_base_);
    running_.store(false);
    control->loopThreadId.store(std::thread::id{});
}

void EventSystem::StartBackgroundLoop()
{
    std::shared_ptr<EventThreadControl> control = impl_->threadControl;
    if (IsLoopThread(*control)) {
        running_.store(false);
        return;
    }

    // Claim the previous thread with the same mutex Stop uses, join it, then
    // publish the new one. A concurrent Stop waits for that join instead of
    // calling join() on eventThread as well.
    JoinClaimedThread(control, TakeEventThreadForJoin(control), event_base_);

    std::unique_lock<std::mutex> lock(control->mutex);
    while (control->joinInProgress) {
        control->joinCv.wait(lock);
    }
    if (control->thread.joinable()) {
        if (control->thread.get_id() == std::this_thread::get_id()) {
            running_.store(false);
        }
        return;
    }
    control->thread = std::thread([this]() { RunEventLoop(); });
}

void EventSystem::JoinEventThread()
{
    std::shared_ptr<EventThreadControl> control = impl_->threadControl;
    // Called from the loop thread (callback or Stop(false) on that thread):
    // do not join ourselves. Another thread's Stop(false) performs the join.
    JoinClaimedThread(control, TakeEventThreadForJoin(control), event_base_);
}

void EventSystem::Stop(bool runInCallback)
{
    if (event_base_ == nullptr) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "The event system is not initialized.");
        return;
    }

    if (running_.exchange(false)) {
        event_base_loopbreak(event_base_);
    }

    if (runInCallback) {
        return;
    }
    JoinEventThread();
}

struct event_base* EventSystem::GetEventBase() const
{
    return event_base_;
}

} // namespace Mcp
