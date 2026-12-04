/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#include "event_system.h"

#include <event2/util.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <cstring>
#include <memory>
#include <thread>
#include <type_traits>
#include <unordered_map>

#include "mcp_log.h"
#include "shared/thread_utils.h"
#include "platform_compat.h"

namespace Mcp {

using EventMask = std::underlying_type_t<EventType>;

constexpr long MS_PER_SECOND = 1000;
constexpr long US_PER_MS = 1000;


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

    ~Impl()
    {
        if (eventThread.joinable()) {
            eventThread.join();
        }
    }

    bool enableThreadSupport{false};
    std::atomic<int> nextEventId{1};
    std::unordered_map<int, std::unique_ptr<EventData>> events;
    // Notify-channel events indexed by their registered read fd (guarded by the
    // EventSystem mutex). Keeps ReadEventFd O(1) without exposing raw pointers.
    std::unordered_map<int, EventData*> notifyEventsByFd;
    std::thread eventThread;
};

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

    if (runInBackground) {
        if (impl_->eventThread.joinable()) {
            impl_->eventThread.join();
        }

        impl_->eventThread = std::thread([this]() {
            SetCurrentThreadName("MCP-Event-" + std::to_string(eventThreadIndex_));
            event_base_dispatch(event_base_);
            running_.store(false);
        });
    } else {
        event_base_dispatch(event_base_);
        running_.store(false);
    }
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
    if (!impl_->eventThread.joinable()) {
        return;
    }
    if (impl_->eventThread.get_id() == std::this_thread::get_id()) {
        // The event thread is still inside a callback; the owner must keep this
        // object alive until a different thread calls Stop() and joins.
        return;
    }
    impl_->eventThread.join();
}

struct event_base* EventSystem::GetEventBase() const
{
    return event_base_;
}

} // namespace Mcp
