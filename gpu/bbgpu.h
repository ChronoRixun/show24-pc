/* C interface of the GPU library (gpu/): shadPS4's Liverpool/Vulkan video core,
 * GnmDriver, VideoOut and kernel event queues, adapted to the native loader. */
#ifndef BBGPU_H
#define BBGPU_H
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
typedef struct {
    const char *title;          /* window title */
    const char *serial;         /* CUSA id, names the pipeline cache */
    const char *user_dir;       /* pipeline cache/logs directory */
    uint32_t sdk_version;       /* from the eboot's procparam */
    uint32_t psf_attributes;    /* param.sfo ATTRIBUTE */
    int32_t width, height;      /* initial window size */
    void (*on_window_close)(void);
} BbGpuConfig;
/* Registers kernel event queues (needed with or without graphics). */
void bbgpu_register_kernel(void);
/* Co-op: the game folder and param.sfo identity for the network and PSN libraries. */
void bbnet_configure(const char *app0, const char *serial, const char *title, const char *app_ver);
/* Creates window, Vulkan device, presenter and GPU command processor. */
int bbgpu_init(const BbGpuConfig *config);
/* Function for an imported NID ("NID#lib#mod"), or 0 when the GPU library does not provide it. */
uintptr_t bbgpu_resolve(const char *scoped_nid);
/* Called first by the loader's SIGSEGV handler: 1 when a GPU page-tracking fault was handled. */
int bbgpu_handle_fault(void *ucontext, void *address);
/* BB_WRITE_LOG=1: prints the logged GPU-side writes to guest memory near the fault. */
void bbgpu_dump_guest_writes(void *ucontext);
/* Keyboard text entry through the game window (IME dialog). begin returns 0 when
 * no window exists; poll returns 0 typing, 1 confirmed, 2 cancelled (UTF-8 text). */
int bbgpu_text_input_begin(const char *initial_utf8, const char *prompt_utf8);
int bbgpu_text_input_poll(char *out_utf8, uint64_t size);
typedef struct {
    const char *title;
    int64_t modified;
} BbGpuSaveRow;
enum {
    BBGPU_SAVE_UP = 1, BBGPU_SAVE_DOWN = 2, BBGPU_SAVE_CONFIRM = 4, BBGPU_SAVE_CANCEL = 8,
    BBGPU_SAVE_RELEASED = 16, /* no button is held */
    BBGPU_SAVE_PENDING = -2, BBGPU_SAVE_CANCELLED = -1
};
/* What the chosen save is for: loading, being replaced when all places are taken, or being deleted. The last two ask once
 * more before they count. */
enum { BBGPU_SAVE_TO_LOAD, BBGPU_SAVE_TO_REPLACE, BBGPU_SAVE_TO_DELETE };
/* Begin copies the rows. Poll returns pending, cancelled or a row index. */
int bbgpu_save_list_begin(const BbGpuSaveRow *rows, uint32_t count, uint32_t selected, int use);
int bbgpu_save_list_poll(uint32_t pressed);
void bbgpu_save_list_end(void);
/* 1 while the in-game settings menu is open: the game's pad input is held neutral. */
int bbgpu_overlay_captures_input(void);
/* Button prompts (button_prompts.cpp), the device used last: 0 keyboard or mouse (pictures of the
 * bound keys), 1 a PlayStation controller (the game's own buttons), 2 an Xbox or other controller
 * (Xbox buttons). */
void bbgpu_prompts_controller(int device);
/* Mouse controls: look=1 captures the cursor while the game window has the focus (relative
 * mode). sample returns the motion (pixels) and wheel steps since the last call and the held
 * buttons (1 left, 2 right, 4 middle, 8 X1, 16 X2); 1 while the cursor is captured. */
void bbgpu_mouse_configure(int look);
/* Heading (degrees, about the vertical axis) of the camera the game last rendered with and how old
 * it is; 0 before the first frame with a known camera. */
int bbgpu_camera_yaw(float *yaw_degrees, double *age_seconds);
int bbgpu_mouse_sample(float *dx, float *dy, uint32_t *buttons, int *wheel);
/* In-game trophy notice (the overlay draws it for a few seconds, one at a time): grade 1 platinum,
 * 2 gold, 3 silver, 4 bronze; png is the trophy's icon (a PNG file) or empty. */
void bbgpu_trophy_notify(int grade, const char *game, const char *name, const void *png, uint64_t png_size);
/* Local service for supported MLB The Show builds (gpu/bbnet/local_service.cpp).
 * request: --local-service-ca (title NULL) or --show23-local-ca (title "CUSA35521") was given
 * (0 ok). verify: title, eboot.bin and preparation record, exits on mismatch. trust_record: the
 * verified build's trust record offset. install_trust: the local CA into that record. */
int local_service_request(const char *ca_path, const char *title);
int local_service_set_address(const char *address);
uint64_t local_service_trust_record(void);
int local_service_requested(void);
void local_service_login_seen(void);
void local_service_verify(const char *app0, const char *boot_file, const char *serial, const char *app_ver);
void local_service_install_trust(unsigned char *image, uint64_t bytes_from_record);
int show24_pvp_install(unsigned char *image, uint64_t size);
/* 1 while a match against another player is connected. */
int show24_match_running(void);
/* light_spread in bbport.ini, read by bbgpu_init (src/runtime_light_spread.c). */
int bbgpu_light_spread(void);
/* Number of symbols registered by the vendored libraries (diagnostics). */
unsigned bbgpu_symbol_count(void);
#ifdef __cplusplus
}
#endif
#endif
