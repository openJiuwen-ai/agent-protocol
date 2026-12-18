/* Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved. */
#pragma once

#include "server/task_store.h"

namespace A2A::Server {
/** Open a dedicated task database. Requires A2A_ENABLE_SQLITE. Throws on storage errors. */
std::shared_ptr<TaskStore> CreateSqliteTaskStore(const std::string& path);
} // namespace A2A::Server
