// SPDX-License-Identifier: GPL-2.0-or-later
#include <cstdlib>
#include <chrono>
#include <cstdint>
#include <cstddef>
#include "bbport_toggles.h"
#include "bbport_waitstats.h"
// Renderer tests have no guest process. Clock/host-thread services work; guest accesses abort.
extern "C" {
__thread sigjmp_buf* runtime_fault_recover = nullptr;
#ifdef _WIN32
int bb_setjmp(sigjmp_buf) { std::abort(); }
void bb_longjmp(sigjmp_buf, int) { std::abort(); }
#endif
uint64_t runtime_disabled_optimizations = 0;
uint64_t runtime_tsc_frequency() { return 1000000000; }
int runtime_file_translate(const char*, char*, size_t) { std::abort(); }
uint64_t runtime_memory_clamp(uintptr_t, uint64_t) { std::abort(); }
uint64_t runtime_process_time_us() { return std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::steady_clock::now().time_since_epoch()).count(); }
int runtime_memory_region(uintptr_t, uintptr_t*, uintptr_t*, int*) { std::abort(); }
void runtime_memory_set_gpu_hooks(void (*)(uintptr_t, uint64_t),
    void (*)(uintptr_t, uint64_t), void (*)(uintptr_t, uint64_t)) { std::abort(); }
void runtime_thread_attach_host(const char*) {}
uint64_t runtime_wait_begin() { return 0; }
void runtime_wait_end(const char*, uint64_t) {}
#ifdef _WIN32
int32_t runtime_thread_spawn(void**, void* __attribute__((sysv_abi)) (*)(void*), void*, uint64_t,
                             const char*) { std::abort(); }
int32_t runtime_thread_join_spawned(void*, void**) { std::abort(); }
#endif
void runtime_memory_gpu_protect(uintptr_t, uint64_t, int, int) { std::abort(); }
void runtime_restart() { std::abort(); }
int runtime_finish_writing(unsigned, void (*)(void)) { std::abort(); }
uint64_t runtime_process_time_counter() { return runtime_process_time_us() * 1000; }
int32_t* runtime_errno() { static thread_local int32_t error; return &error; }
int runtime_memory_write_backing(uintptr_t, const void*, uint64_t) { std::abort(); }
}

