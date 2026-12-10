// Copyright 2026 gitgiovik
// SPDX-License-Identifier: GPL-2.0-or-later
//
// Epomaker x Feker Galaxy80 (SONiX SN32F248BF): board bring-up, safety layers and QMK hooks.
// "minimal" keymap (RGB_MATRIX_ENABLE = no): LEDs forced off, polled scan, USB only. Full images:
// CT16B1 LED engine with the key scan in its ISR (g80_rgb.c), stock functions (g80_fn.c and
// friends), radio link (g80_radio.c). Every minimal-image safety layer below applies to both;
// the LED engine only adds "LEDs off first" (g80_led_shutdown) to the exit paths.
//
// Safety layers implemented here (recovery paths: docs/recovery.md):
//   1. early_hardware_init_pre(): before clocks, RAM init and USB, raw-register check of
//      Esc (c0/r0) and P (c10/r2, the hardware BOOT column). Pressed -> mask-ROM ISP.
//   2. bootmagic (Esc) and G80_SBOOT (Fn+RShift+Esc) -> bootloader_jump().
//   3. hardware watchdog (~8.2 s nominal, >= ~1 s worst case, reset mode) fed from the
//      main loop, the USB suspend loop, every key event and every VIA command.
//      The suspend loop ends a missed USB wake-up itself (SOF frames moving: forced wake-up) and
//      restarts USB when keys are pressed in it; it stops feeding only if the forced wake-up does
//      not take, so a dead keyboard is never kept alive forever (USB hang recovery, B3, below).
//   4. HardFault / unhandled IRQ / chSysHalt -> fault record (g80_diag) + magic + reset -> normal
//      reboot; the 3rd fault of a power session (count cleared after ~60 s up) or a fault before
//      keyboard_post_init_kb ended -> ROM ISP. (NMI stays with ChibiOS: the ARMv6-M port uses it
//      for context switching.)
//   1b. Esc/P (layer 1) and bootmagic (layer 2) are honoured only after a cold reset: not after a
//      watchdog or software reset (SYS0_RSTST), so a key held during a crash does not end in the ISP.
//   5. no code-option/CS access, never writes the 0xFFFC flag.
//   6. VIA raw HID: the stock updater magic AA 42 89 5A FF 71 62 CC -> ISP, only while the Fn key
//      is physically held (SEC-1).
//
// Pin facts:
//   columns (strobe, driven HIGH one at a time, others LOW): P2.12..P2.0, P2.15, P1.15, P1.13, P1.12
//   rows (sense, active high, external pull-downs):          P3.11..P3.6
//   P3.7 = external RESET pin when SYS0_EXRSTCTRL.RESETDIS=0 -> never written, never an output.
//   P3.6 = SWCLK while SYS0_SWDCTRL.SWDDIS=0 -> SWD disabled like stock (needed for row 5).
//   LED select lines (active high, stock "all off" = output LOW):
//       P0.8..P0.15, P1.0..P1.4, P1.6..P1.11, P1.14, P3.3

#include "galaxy80.h"
#include "g80_test_hooks.h"
#include "g80_diag.h"
#include <stddef.h>
#include <string.h>
#include <hal.h>
#ifdef RGB_MATRIX_ENABLE
#    include "g80_rgb.h"
#endif
#ifdef G80_FEATURES
#    include "g80_fn.h"
#    include "g80_radio.h"
#    include "g80_settings.h"
#    include "g80_via.h"
#    include "g80_lpm.h"
#    include "g80_macro.h"
#    include "usb_main.h"
#    include "usb_descriptor.h"
#    include "usb_device_state.h"
static void g80_usb_task(void);
#endif

/* ------------------------------------------------------------------------- */
/* Pin masks                                                                  */
/* ------------------------------------------------------------------------- */
#define G80_COL_MASK_P2 0x9FFFu   /* P2.0-12, P2.15 */
#define G80_COL_MASK_P1 0xB000u   /* P1.12, P1.13, P1.15 */
#define G80_ROW_MASK_P3 0x0FC0u   /* P3.6-11 */
/* The LED select masks are plain numbers: fault_to_isp() pastes them into assembly. */
#define G80_LED_MASK_P0 0xFF00    /* P0.8-15 */
#define G80_LED_MASK_P1 0x4FDF    /* P1.0-4, P1.6-11, P1.14 */
#define G80_LED_MASK_P3 0x0008    /* P3.3 */

#define G80_ESC_COL_P2 (1u << 12) /* c0  = P2.12 */
#define G80_ESC_ROW_P3 (1u << 11) /* r0  = P3.11 */
#define G80_P_COL_P2 (1u << 2)    /* c10 = P2.2 (BOOT pin) */
#define G80_P_ROW_P3 (1u << 9)    /* r2  = P3.9 */

/* P3 rows P3.6-11: CFG field (2 bits per pin, 00 = pull-up, 10 = no pull) and its "no pull" value. */
#define G80_ROWS_CFG_MASK 0x00FFF000u
#define G80_ROWS_CFG_NOPULL 0x00AAA000u

/* GPIOn_CFG: 2 bits per pin. 00 = pull-up, 10 = no pull (Schmitt on, reset default). */
#define G80_CFG_P0 0xAAAA8000u    /* P0.0-6 pull-up (stock), P0.7 no pull, P0.8-15 outputs */
#define G80_CFG_P1 0xAAAAA2AAu    /* P1.5 pull-up (unused input, stock), rest outputs */
#define G80_CFG_P2 0x82AAAAAAu    /* P2.13, P2.14 pull-up (unused inputs, stock), rest outputs */
#define G80_CFG_P3 0x00AAA280u    /* P3.0-2 pull-up, P3.3 out, P3.4 no pull, P3.5 pull-up,
                                     P3.6-11 no pull (rows have external pull-downs) */

/* ------------------------------------------------------------------------- */
/* Watchdog (SN32F240B datasheet ch. 9: clock = ILRC 32 kHz, /128 fixed)      */
/* timeout = (TC+1) * 128 * 2^PRE / 32000 s                                  */
/* ------------------------------------------------------------------------- */
/* G80_WDT_PRE / G80_WDT_TC: config.h */
#define G80_WDKEY 0x5AFA0000u
#define G80_WDT_FEED_VALUE 0x55AAu
#define G80_WDT_AHBCLKEN (1u << 24)

static inline void g80_wdt_stop(void) {
    SN_SYS1->AHBCLKEN |= G80_WDT_AHBCLKEN; /* register block clock, needed for the write */
    (void)SN_SYS1->AHBCLKEN;
    SN_WDT->CFG = G80_WDKEY; /* WDTEN=0, WDTIE=0 (reset mode), WDTINT cleared */
}

static inline void g80_wdt_feed(void) {
    SN_WDT->FEED = G80_WDKEY | G80_WDT_FEED_VALUE;
}

static bool g80_wdt_running = false;

/* Feed point for long keyboard-level operations outside the main loop (flash writes in
 * g80_perkey.c / g80_settings.c). Same feed as the main loop; no-op before start. */
void g80_wdt_kick(void) {
    if (g80_wdt_running) {
        g80_wdt_feed();
    }
}

#ifdef G80_FEATURES
/* also used by g80_wdt_resume(): kept inline so the boot start stays in keyboard_post_init_kb */
#    define G80_WDT_START_ATTR inline __attribute__((always_inline))
#else
#    define G80_WDT_START_ATTR
#endif
static G80_WDT_START_ATTR void g80_wdt_start(void) {
    g80_wdt_stop();
    SN_SYS1->APBCP1 = (SN_SYS1->APBCP1 & ~(7u << 20)) | ((uint32_t)G80_WDT_PRE << 20);
    SN_WDT->TC = G80_WDKEY | (uint32_t)G80_WDT_TC;
    g80_wdt_feed();
    SN_WDT->CFG = G80_WDKEY | 1u; /* WDTEN=1, reset mode */
    g80_wdt_running = true;
}

#ifdef G80_FEATURES
/* Deep sleep (g80_lpm.c, interrupts masked): the watchdog runs on ILRC and would reset the sleeping
 * keyboard, so it is stopped right before the clock switch and fully re-initialised first on wake. */
void g80_wdt_suspend(void) {
    g80_wdt_stop();
    g80_wdt_running = false;
}

void g80_wdt_resume(void) {
    g80_wdt_start();
}
#endif

/* ------------------------------------------------------------------------- */
/* Bootloader entry                                                           */
/* ------------------------------------------------------------------------- */
/* Same magic location/value as platforms/chibios/bootloaders/sn32_dfu.c */
#define G80_SYMVAL(sym) (uint32_t)(((uint8_t *)&(sym)) - ((uint8_t *)0))
extern uint32_t __ram0_end__;
#define G80_BOOT_MAGIC 0xDEADBEEF /* also tested in g80_diag_boot() */
#define G80_MAGIC_ADDR ((volatile uint32_t *)(G80_SYMVAL(__ram0_end__) - 4))

/* Overrides the weak SonixQMK bootloader_jump(): identical, plus watchdog stop. */
void bootloader_jump(void) {
#ifdef RGB_MATRIX_ENABLE
    g80_led_shutdown(); /* LEDs off in hardware and LED ISR stopped, before anything else */
#endif
    /* Release every key on the host first: otherwise keys held at the moment of the jump
     * stay "pressed" in Windows until they are pressed again (seen on 2026-10-17). */
    clear_keyboard();
    wait_ms(30);
    g80_wdt_stop();
    *G80_MAGIC_ADDR = G80_BOOT_MAGIC;
    __DSB();
    NVIC_SystemReset();
}

/* Overrides the weak sn32_dfu.c mcu_reset() (QK_REBOOT, soft reset): stop the watchdog
 * first so a software reset can never leave it running with a stale configuration. Keys are
 * released on the host first, as in bootloader_jump(). */
void mcu_reset(void) {
#ifdef RGB_MATRIX_ENABLE
    g80_led_shutdown();
#endif
    clear_keyboard();
    wait_ms(30);
    g80_wdt_stop();
    __DSB();
    NVIC_SystemReset();
    while (1) {
    }
}

/* Register addresses the fault path pastes into assembly (no C runtime there); the assertions tie
 * them to the device headers. */
#define G80_STR_(x) #x
#define G80_STR(x) G80_STR_(x)
#define G80_GPIO0_BCLR 0x40044028
#define G80_GPIO1_BCLR 0x40046028
#define G80_GPIO3_BCLR 0x4004A028
#define G80_SYS1_AHBCLKEN 0x4005E000
#define G80_CT16B1_PWMIOENB 0x400020A0
#define G80_SCB_AIRCR 0xE000ED0C
#define G80_SCB_AIRCR_RESET 0x05FA0004 /* VECTKEY | SYSRESETREQ */
_Static_assert(SN_GPIO0_BASE + offsetof(SN_GPIO0_Type, BCLR) == G80_GPIO0_BCLR, "GPIO0 BCLR address");
_Static_assert(SN_GPIO1_BASE + offsetof(SN_GPIO0_Type, BCLR) == G80_GPIO1_BCLR, "GPIO1 BCLR address");
_Static_assert(SN_GPIO3_BASE + offsetof(SN_GPIO3_Type, BCLR) == G80_GPIO3_BCLR, "GPIO3 BCLR address");
_Static_assert(SN_SYS1_BASE + offsetof(SN_SYS1_Type, AHBCLKEN) == G80_SYS1_AHBCLKEN, "SYS1 AHBCLKEN address");
_Static_assert(SN_CT16B1_BASE + offsetof(SN_CT16B1_Type, PWMIOENB) == G80_CT16B1_PWMIOENB, "CT16B1 PWMIOENB address");

/* Fault path: no stack use, no C runtime assumptions (the record address is a link-time constant).
 * Records the fault in g80_diag: entered from an exception (LR = EXC_RETURN, top nibble 0xF), the
 * frame is on MSP or PSP (EXC_RETURN bit 2); only if that SP leaves a whole 32-byte frame inside
 * the 8 KiB of RAM are the stacked PC (+24) and LR (+20) read, so a corrupt SP can never fault
 * again here (a fault inside HardFault = lockup on the M0). From chSysHalt (a plain call) LR is
 * the caller and is stored as is, PC 0. Then fault_count + 1 (saturating at 255), the fault magic
 * at __ram0_end__-4 and a system reset (AIRCR.SYSRESETREQ). The early hook decides firmware or
 * ROM ISP (g80_diag_boot). The watchdog is reset by the system reset. */
__attribute__((naked, noreturn, used)) void galaxy80_fault_to_isp(void) {
    __asm__ volatile(
        "cpsid i                 \n"
#ifdef RGB_MATRIX_ENABLE
        /* LEDs off without stack: the 21 select lines LOW (BCLR), then the PWM detached from
         * the column pins (CT16B1_PWMIOENB = 0) only if the CT16B1 clock is enabled. */
        "ldr   r0, =" G80_STR(G80_GPIO0_BCLR) "\n"
        "ldr   r1, =" G80_STR(G80_LED_MASK_P0) "\n"
        "str   r1, [r0]          \n"
        "ldr   r0, =" G80_STR(G80_GPIO1_BCLR) "\n"
        "ldr   r1, =" G80_STR(G80_LED_MASK_P1) "\n"
        "str   r1, [r0]          \n"
        "ldr   r0, =" G80_STR(G80_GPIO3_BCLR) "\n"
        "movs  r1, #" G80_STR(G80_LED_MASK_P3) "\n"
        "str   r1, [r0]          \n"
        "ldr   r0, =" G80_STR(G80_SYS1_AHBCLKEN) "\n"
        "ldr   r1, [r0]          \n"
        "lsl   r1, r1, #24       \n" /* bit 7 (CT16B1CLKEN) -> N flag */
        "bpl   2f                \n"
        "ldr   r0, =" G80_STR(G80_CT16B1_PWMIOENB) "\n"
        "movs  r1, #0            \n"
        "str   r1, [r0]          \n"
        "2:                      \n"
#endif
        "mov   r2, lr            \n"
        "ldr   r3, =g80_diag     \n"
        "str   r2, [r3, #" G80_STR(G80_DIAG_OFF_FAULT_LR) "]\n"
        "movs  r1, #0            \n"
        "str   r1, [r3, #" G80_STR(G80_DIAG_OFF_FAULT_PC) "]\n"
        "lsr   r0, r2, #28       \n"
        "cmp   r0, #15           \n"
        "bne   3f                \n" /* not EXC_RETURN: called (chSysHalt) */
        "mrs   r0, msp           \n"
        "lsl   r1, r2, #29       \n" /* EXC_RETURN bit 2 -> N: frame on PSP */
        "bpl   4f                \n"
        "mrs   r0, psp           \n"
        "4:                      \n"
        "ldr   r1, =0x20000000   \n"
        "sub   r1, r0, r1        \n" /* SP - RAM base, unsigned: below the base wraps high */
        "ldr   r2, =0x1FE0       \n" /* 8 KiB - 32: the whole frame inside RAM */
        "cmp   r1, r2            \n"
        "bhi   3f                \n"
        "ldr   r1, [r0, #24]     \n" /* stacked PC */
        "str   r1, [r3, #" G80_STR(G80_DIAG_OFF_FAULT_PC) "]\n"
        "ldr   r1, [r0, #20]     \n" /* stacked LR */
        "str   r1, [r3, #" G80_STR(G80_DIAG_OFF_FAULT_LR) "]\n"
        "3:                      \n"
        "ldrb  r1, [r3, #" G80_STR(G80_DIAG_OFF_FAULT_COUNT) "]\n"
        "add   r1, #1            \n"
        "lsr   r0, r1, #8        \n"
        "bne   5f                \n" /* 255 stays 255 */
        "strb  r1, [r3, #" G80_STR(G80_DIAG_OFF_FAULT_COUNT) "]\n"
        "5:                      \n"
        "ldr   r0, =__ram0_end__ - 4 \n"
        "ldr   r1, =" G80_STR(G80_FAULT_MAGIC) "\n"
        "str   r1, [r0]          \n"
        "dsb                     \n"
        "ldr   r0, =" G80_STR(G80_SCB_AIRCR) "\n"
        "ldr   r1, =" G80_STR(G80_SCB_AIRCR_RESET) "\n" /* VECTKEY | SYSRESETREQ */
        "str   r1, [r0]          \n"
        "dsb                     \n"
        "1: b 1b                 \n"
        ".ltorg                  \n");
}

/* Fault vectors (weak in ChibiOS vectors.S). Cortex-M0 has only NMI and HardFault.
 * NMI_Handler is NOT overridden: the ChibiOS ARMv6-M port (chcore.c) uses the NMI for
 * its context-switch return path. _unhandled_exception catches every exception/IRQ
 * vector that has no driver handler (spurious interrupts). */
__attribute__((naked, noreturn)) void HardFault_Handler(void) {
    /* long branch: with LTO the target can be out of reach of a 16-bit "b" (no stack used) */
    __asm__ volatile("ldr r0, =galaxy80_fault_to_isp \n"
                     "bx  r0                     \n");
}
__attribute__((naked, noreturn)) void _unhandled_exception(void) {
    /* long branch: with LTO the target can be out of reach of a 16-bit "b" (no stack used) */
    __asm__ volatile("ldr r0, =galaxy80_fault_to_isp \n"
                     "bx  r0                     \n");
}

/* ------------------------------------------------------------------------- */
/* Early key check (runs before sn32_clock_init, before .data/.bss init)      */
/* Only locals + peripheral registers. Must stay tiny and self-contained.     */
/* ------------------------------------------------------------------------- */
#define G80_EARLY_SETTLE 400u /* nop-loop iterations (~4-5 cycles each): runs at the post-reset
                               * clock (12 MHz IHRC) -> roughly 130-170 us per settle */
#define G80_EARLY_ROUNDS 8u

static inline __attribute__((always_inline)) void g80_spin(uint32_t n) {
    while (n--) {
        __asm__ volatile("nop");
    }
}

/* Differential check: row must be LOW while every column is driven LOW and HIGH while
 * only the tested column is driven HIGH, for G80_EARLY_ROUNDS consecutive rounds.
 * A stuck-high or floating row therefore never produces a false "pressed". */
static __attribute__((noinline)) bool g80_early_key(uint32_t col_bit_p2, uint32_t row_bit_p3) {
    for (uint32_t i = 0; i < G80_EARLY_ROUNDS; i++) {
        SN_GPIO2->BCLR = col_bit_p2;
        g80_spin(G80_EARLY_SETTLE);
        if (SN_GPIO3->DATA & row_bit_p3) {
            return false;
        }
        SN_GPIO2->BSET = col_bit_p2;
        g80_spin(G80_EARLY_SETTLE);
        if (!(SN_GPIO3->DATA & row_bit_p3)) {
            SN_GPIO2->BCLR = col_bit_p2;
            return false;
        }
    }
    SN_GPIO2->BCLR = col_bit_p2;
    return true;
}

static __attribute__((noreturn)) void g80_jump_to_rom_isp(void) {
    g80_wdt_stop();
    void (*rom_isp)(void) = (void (*)(void))SN32_BOOTLOADER_ADDRESS; /* 0x1FFF0301 */
    rom_isp();
    while (1) {
    }
}

void early_hardware_init_pre(void) {
    /* (0) reset cause, before anything else: SYS0_RSTST, then write-1-to-clear so the next boot
     * sees only its own flags. VERIFY ON HARDWARE: that the flags clear this way and that the mask
     * ROM boot code leaves them set for us (if it clears them, rst is 0: treated as cold below). */
    const uint32_t rst = SN_SYS0->RSTST & G80_RSTF_ALL;
    SN_SYS0->RSTST     = rst;
    const uint32_t magic = *G80_MAGIC_ADDR;
    if (magic == G80_BOOT_MAGIC || magic == G80_FAULT_MAGIC) {
        *G80_MAGIC_ADDR = 0;
    }

    /* (a) SonixQMK software request (QK_BOOT, bootmagic): ROM ISP. A fault: ROM ISP only for the
     * 3rd fault of the power session or a fault during init (g80_diag_boot), else normal boot. */
    if (g80_diag_boot(rst, magic)) {
        g80_jump_to_rom_isp();
    }

    /* F-3: the ISP keys count only after a cold reset. After a watchdog or software reset (a fault
     * reboot included) a key still held from before the crash must not send the keyboard to the
     * ISP. RSTST 0 or any POR / EXT / LVD flag: checked as before (fail-safe). */
    if (g80_diag_rst_warm(rst)) {
        return;
    }

    /* (b) Esc or P held at power-on/reset.
     * Rows P3.6-11: input, no pull (their reset state; set explicitly). P3.7 stays an input.
     * Columns: data LOW first, then output -> all 17 columns driven low (stock scheme). */
    SN_GPIO3->MODE &= ~G80_ROW_MASK_P3;
    SN_GPIO3->CFG = (SN_GPIO3->CFG & ~G80_ROWS_CFG_MASK) | G80_ROWS_CFG_NOPULL;
    SN_GPIO2->BCLR = G80_COL_MASK_P2;
    SN_GPIO1->BCLR = G80_COL_MASK_P1;
    SN_GPIO2->MODE |= G80_COL_MASK_P2;
    SN_GPIO1->MODE |= G80_COL_MASK_P1;
    g80_spin(G80_EARLY_SETTLE);

    bool enter = g80_early_key(G80_ESC_COL_P2, G80_ESC_ROW_P3) || g80_early_key(G80_P_COL_P2, G80_P_ROW_P3);

    /* Back to the reset state (inputs) before the ROM or ChibiOS take over. */
    SN_GPIO2->BCLR = G80_COL_MASK_P2;
    SN_GPIO1->BCLR = G80_COL_MASK_P1;
    SN_GPIO2->MODE &= ~G80_COL_MASK_P2;
    SN_GPIO1->MODE &= ~G80_COL_MASK_P1;

    if (enter) {
        g80_jump_to_rom_isp();
    }
}

/* ------------------------------------------------------------------------- */
/* Board init: called from halInit() -> boardInit(), after palInit().         */
/* Puts every pin in a defined, stock-equivalent state with all LEDs off.     */
/* ------------------------------------------------------------------------- */
void board_init(void) {
    /* SWD off, like stock main (0x574): P3.6 (row 5) and P3.5 become GPIO. */
    SN_SYS0->SWDCTRL_b.SWDDIS = 1;

    /* Data set before switching to output: no glitch.
     * LED selects LOW (stock "all off"). Columns HIGH: this is the stock LED-off idle
     * (CT16B1 PWM mode 1 with MR=0 keeps every column output HIGH = LED column driver
     * off); matrix.c only pulls them into "16 LOW + 1 HIGH" for the few us of a read. */
    SN_GPIO0->BCLR = G80_LED_MASK_P0;
    SN_GPIO1->BCLR = G80_LED_MASK_P1;
    SN_GPIO1->BSET = G80_COL_MASK_P1;
    SN_GPIO2->BSET = G80_COL_MASK_P2;
    SN_GPIO3->BCLR = G80_LED_MASK_P3;

    SN_GPIO0->CFG = G80_CFG_P0;
    SN_GPIO1->CFG = G80_CFG_P1;
    SN_GPIO2->CFG = G80_CFG_P2;
    SN_GPIO3->CFG = G80_CFG_P3;

    SN_GPIO0->MODE = G80_LED_MASK_P0;                   /* 0xFF00 */
    SN_GPIO1->MODE = G80_LED_MASK_P1 | G80_COL_MASK_P1; /* 0xFFDF */
    SN_GPIO2->MODE = G80_COL_MASK_P2;                   /* 0x9FFF */
    SN_GPIO3->MODE = G80_LED_MASK_P3;                   /* 0x0008: rows P3.6-11 inputs */

#ifdef G80_FEATURES
    /* LVD reset armed before anything writes flash (F4, v1.1.0; was the first g80_lpm_task() pass,
     * after the EEPROM init and USB): a supply sagging during the boot-time EEPROM work resets
     * cleanly instead of programming at low voltage. SYS0_LVDCTRL = LVDEN | LVDRSTEN | LVDRSTLVL 2
     * (2.40 V), the stock value (@0x06C4). Reset only, never ISP. Not in the minimal image. */
    SN_SYS0->LVDCTRL = G80_LVDCTRL_VALUE;
#endif
}

/* ------------------------------------------------------------------------- */
/* QMK hooks                                                                  */
/* ------------------------------------------------------------------------- */
void keyboard_post_init_kb(void) {
#ifdef G80_FEATURES
    g80_features_init(); /* reads eeconfig_kb and the slow pins, no flash write */
#endif
    /* Started after EEPROM/VIA/bootmagic init so a first-boot EEPROM format can never
     * be interrupted by the watchdog. Init-phase hangs are covered by Esc/P at plug-in. */
    g80_wdt_start();
#ifdef G80_FEATURES
    g80_radio_init(); /* UART2 to the radio module */
#endif
    keyboard_post_init_user();
    g80_diag.stage = 1; /* a fault from now on reboots into the firmware (g80_diag_boot) */
}

void housekeeping_task_kb(void) {
    if (g80_wdt_running) {
        g80_wdt_feed();
    }
    g80_diag_task();
#ifdef G80_FEATURES
    g80_features_task();
    g80_usb_task(); /* USB hang recovery (B3) and host-lost LEDs */
    g80_radio_task();
    g80_lpm_task(); /* deep-sleep countdown, after the radio task (TX state current) */
#endif
    housekeeping_task_user();
}

/* Bootmagic (Esc held, only reached if the early check missed, e.g. a stuck row):
 * the default implementation calls eeconfig_disable(), a flash write in the VIA image,
 * right before jumping. Never write flash on this path. */
void bootmagic_reset_eeprom(void) {}

#ifdef BOOTMAGIC_ENABLE
/* Bootmagic Esc: like the early check, only after a cold reset (F-3). */
bool bootmagic_should_reset(void) {
    return !g80_diag_rst_warm(g80_diag.rstst) && (matrix_get_row(BOOTMAGIC_ROW) & (1 << BOOTMAGIC_COLUMN));
}
#endif

#ifdef G80_FEATURES
/* ------------------------------------------------------------------------- */
/* USB hang recovery (v1.1.0, B3; LLD side: tools/patches/qmk/0002)          */
/* ------------------------------------------------------------------------- */
/* restart_usb_driver() (usb_main.c, weak) = D+ pull-up off, driver stopped, 50 ms, started, pull-up on:
 * the host sees an unplug + plug and re-enumerates the keyboard. That is the only way left to recover
 * a bus the driver lost track of, and Windows releases every key of a removed device. Re-enumerating
 * can wake a sleeping PC (connect event on a suspended port); it is used only where the keyboard is
 * otherwise mute: (a) keys down for a total of >= 1 s (key-down time, taps add up) in one USB suspend
 * without host remote wake-up (>= 4 s with it: QMK's own remote wake-up did not bring the bus back), (b) the keyboard IN endpoint stuck while the
 * host is alive, (c) a key pressed while the LEDs are off because the host was lost. Rate-limited per
 * path; every restart is counted in the reset record (g80_diag, G80_DC_RESTART). */
#    define G80_SUSP_KEY_CALLS 60      /* suspend-loop calls (~17 ms) with a key down: ~1 s */
#    define G80_SUSP_KEY_CALLS_RW 240  /* the same when the host enabled remote wake-up: ~4 s */
#    define G80_SUSP_RESTART_GAP 10000 /* (a) at most once per 10 s */
#    define G80_SUSP_WAKE_GIVEUP 3000  /* still suspended with frames moving 3 s after the forced wake-up:
                                        * stop feeding (watchdog reset ~8 s later) */
#    define G80_IN_STUCK_MS 250        /* (b): a full-speed interrupt transfer takes 1-2 ms */
#    define G80_IN_STUCK_PASSES 16     /* (b): and seen on this many main-loop passes (a long flash
                                        * operation between two passes is not a stuck endpoint) */
#    define G80_IN_RESTART_GAP 5000    /* (b) at most once per 5 s */
#    define G80_DARK_RESTART_GAP 5000  /* (c) at most once per 5 s */
#    define G80_DARK_KEY_MS 100        /* (c): a matrix change this recent counts as the key event */

extern volatile uint8_t sn32_usb_ep_ack; /* patch 0002: bit ep = EPn completed a transaction */
#    define G80_USB_STATUS_REMOTE_WAKEUP 2u /* USBD1.status bit (chibios.c USB_GETSTATUS_REMOTE_WAKEUP_ENABLED) */


/* USB guard state, one block (one literal per function instead of one per variable: flash budget) */
static struct {
    uint32_t host_frame_t; /* last frame number change */
    uint32_t host_t;       /* last time the host was seen alive */
    uint32_t rst_t;        /* last B3 restart (0 = none yet) */
    uint16_t host_frame;
    uint16_t susp_frame;
    uint16_t susp_wake_t;  /* forced wake-up time */
    uint16_t in_stuck_t;   /* first pass of the current IN-stuck run */
    uint8_t  in_stuck_n;   /* passes in the current IN-stuck run (0 = none) */
    uint8_t  susp_live;    /* consecutive suspend-loop calls with the frame number moving */
    uint8_t  susp_keys;    /* suspend-loop calls with a key down in this episode */
    bool     susp_woke;    /* forced wake-up done, not yet cleared (housekeeping 3 s later, frozen frames) */
    bool     in_susp;      /* inside a suspend-loop episode (cleared by every housekeeping pass) */
    bool     frames_seen;
    bool     host_dark;    /* LEDs switched off here (not by a USB suspend) */
} g80u;

/* restart_usb_driver() + keys released, unless the last B3 restart is less than gap ms old.
 * The restart comes first: with the bus stopped clear_keyboard() can not block in send_report()
 * (100 ms per report on a stuck endpoint); it still clears every key, mod and extra key in QMK. */
static bool g80_usb_restart(uint16_t gap) {
    if (g80u.rst_t != 0 && timer_elapsed32(g80u.rst_t) < gap) {
        return false;
    }
    restart_usb_driver(&USBD1);
    clear_keyboard();
    g80u.rst_t = timer_read32() & ~1u; /* never ahead of the clock (0 = "none yet": only at t < 2 ms) */
    g80_diag_count(G80_DC_RESTART);
    return true;
}

/* USB suspend loop guard. QMK's suspend loop (chibios.c protocol_pre_task: while (USBD1.state ==
 * USB_SUSPENDED) suspend_power_down()) has no exit of its own and runs no keyboard task: no report,
 * no release, no housekeeping. A host that really suspended the port sends no SOF, so the 11-bit frame
 * number stands still.
 * - Frames moving for G80_SUSPEND_LIVE_CALLS consecutive calls (~17 ms each): the "suspended" state is
 *   stale (a resume the driver missed). PHY/ESD back on and the driver's wake-up path run here, as the
 *   LLD wake-up interrupt does (state back to the one before the suspend, QMK wake-up event). Once per
 *   episode; if the keyboard is still suspended with frames moving G80_SUSP_WAKE_GIVEUP ms later, the
 *   loop stops feeding and the watchdog resets it (the v1.0.0 behaviour, now the backstop).
 * - A key down while suspended (see g80_usb_restart above): restart_usb_driver().
 * Bounded: the watchdog is fed unless the backstop fires. */
#    ifndef G80_SUSPEND_LIVE_CALLS
#        define G80_SUSPEND_LIVE_CALLS 30 /* ~0.5 s of SOF traffic while "suspended" */
#    endif

/* Host-lost detection: many PCs keep the USB 5 V on when
 * switched off, so the keyboard stays powered, but the host is gone without the bus being seen as
 * suspended (port reset / left unconfigured, or a reboot with nobody to enumerate it), and QMK's
 * RGB sleep only follows USB suspend. The main loop now wants a live host for the LEDs: SOF frames
 * moving (a running host sends one per ms) or, until frames were ever seen moving, USB_ACTIVE (so a
 * frame register that never moves can not darken a live PC). Host lost for G80_HOST_LOST_MS ->
 * LEDs off through the same path as USB suspend; back on when the host is there again.
 * Wired only: wireless must skip this while the radio is the transport. */
#    ifndef G80_HOST_LOST_MS
#        define G80_HOST_LOST_MS 2000
#    endif
#    define G80_HOST_FRAME_MS 50 /* no frame change for this long = no SOF */

static void g80_host_seen(void) {
    g80u.host_t = g80u.host_frame_t = timer_read32();
}

static void g80_host_task(void) {
    if (g80_wl_active()) { /* no USB host in wireless: the LEDs follow the radio */
        g80u.host_t = timer_read32();
        if (g80u.host_dark) {
            g80u.host_dark = false;
            rgb_matrix_set_suspend_state(false);
        }
        return;
    }
    if (USBD1.state == USB_STOP) {
        return; /* USB clock off (switching to wireless): no frame register to read */
    }
    const uint16_t f = (uint16_t)usbGetFrameNumberX(&USBD1);
    if (f != g80u.host_frame) {
        g80u.host_frame   = f;
        g80u.host_frame_t = timer_read32();
        g80u.frames_seen  = true;
    }
    const bool alive = g80u.frames_seen ? timer_elapsed32(g80u.host_frame_t) < G80_HOST_FRAME_MS : USBD1.state == USB_ACTIVE;
    if (alive) {
        g80u.host_t = timer_read32();
        if (g80u.host_dark) {
            g80u.host_dark = false;
            rgb_matrix_set_suspend_state(false);
        }
    } else if (!g80_frst_running && timer_elapsed32(g80u.host_t) >= G80_HOST_LOST_MS && !rgb_matrix_get_suspend_state()) {
        /* also after a USB suspend/wake-up cycle lit them again while the host is still gone */
        g80u.host_dark = true;
        rgb_matrix_set_suspend_state(true);
    }

    /* (b) IN-endpoint watchdog: configured, host alive (frames moving), and the keyboard endpoint
     * (EP1; in report protocol also the shared EP: NKRO and extra keys) "transmitting" without a single
     * completed transaction for G80_IN_STUCK_MS over G80_IN_STUCK_PASSES passes. A busy endpoint
     * completes one every 1-2 ms (sn32_usb_ep_ack, set by the USB ISR). The boot protocol (BIOS) polls
     * only EP1, so the shared EP is not watched there. */
    const uint8_t ack = sn32_usb_ep_ack;
    sn32_usb_ep_ack   = 0; /* an ack set in between is lost: one pass, far below the threshold */
    const uint16_t watch = (1u << KEYBOARD_IN_EPNUM) | (usb_device_state_get_protocol() == USB_PROTOCOL_REPORT ? (1u << SHARED_IN_EPNUM) : 0u);
    if (USBD1.state == USB_ACTIVE && alive && (USBD1.transmitting & watch & ~(uint16_t)ack)) {
        if (g80u.in_stuck_n == 0) {
            g80u.in_stuck_t = timer_read();
        }
        if (g80u.in_stuck_n < 255) {
            g80u.in_stuck_n++;
        }
        if (g80u.in_stuck_n >= G80_IN_STUCK_PASSES && timer_elapsed(g80u.in_stuck_t) >= G80_IN_STUCK_MS && g80_usb_restart(G80_IN_RESTART_GAP)) {
            g80_diag_count(G80_DC_IN_STUCK);
        }
    } else {
        g80u.in_stuck_n = 0;
    }

    /* (c) host lost (LEDs dark) and a key event: the PC may be back without re-enumerating us */
    if (g80u.host_dark && last_matrix_activity_elapsed() < G80_DARK_KEY_MS) {
        g80_usb_restart(G80_DARK_RESTART_GAP);
    }
}

/* any key down in the matrix (in the suspend loop: as scanned by suspend_wakeup_condition()) */
static bool g80_any_key(void) {
    for (uint8_t r = 0; r < MATRIX_ROWS; r++) {
        if (matrix_get_row(r)) {
            return true;
        }
    }
    return false;
}

void suspend_power_down_kb(void) {
    g80_wl_suspend_check(); /* slider ON while the PC sleeps: leave the loop for wireless */
    if (USBD1.state == USB_STOP) {
        if (g80_wdt_running) {
            g80_wdt_feed();
        }
        return; /* just stopped: the loop ends, no frame register to read with the USB clock off */
    }
    if (!g80u.in_susp) {
        g80u.in_susp   = true;
        g80u.susp_keys = 0;
        g80_diag_count(G80_DC_SUSPEND);
    }
    g80_diag.live.usb = USB_SUSPENDED | ((SN32_USB->CFG & mskPHY_EN) ? 0u : G80_DIAG_USB_PHY_OFF);
    bool           feed = true;
    const uint16_t f    = (uint16_t)usbGetFrameNumberX(&USBD1);
    if (f != g80u.susp_frame) {
        g80u.susp_frame = f;
        if (g80u.susp_live < 255) {
            g80u.susp_live++;
        }
    } else {
        g80u.susp_live = 0;
        g80u.susp_woke = false; /* bus really idle: a later stale suspend gets its own wake-up */
    }
    if (g80u.susp_live >= G80_SUSPEND_LIVE_CALLS) {
        if (!g80u.susp_woke) {
            g80u.susp_woke   = true;
            g80u.susp_wake_t = timer_read();
            g80_diag_count(G80_DC_WAKE);
            /* what the LLD does on BUS_WAKEUP, from thread context: the USB interrupt is masked in the
             * NVIC for the whole sequence (the event callback re-enables interrupts through its
             * FromISR unlock, and the USB ISR shares the driver state and QMK's event queue) */
            NVIC_DisableIRQ(SN32_USB_NUMBER);
            osalSysLock();
            SN32_USB->CFG |= (mskESD_EN | mskPHY_EN);
            _usb_wakeup(&USBD1); /* no-op unless USB_SUSPENDED; QMK queues resumed, WAKEUP event */
            osalSysUnlock();
            NVIC_EnableIRQ(SN32_USB_NUMBER);
        } else if (timer_elapsed(g80u.susp_wake_t) >= G80_SUSP_WAKE_GIVEUP) {
            feed = false; /* backstop: watchdog reset */
        }
    }
    if (g80_any_key()) {
        if (g80u.susp_keys < 255) {
            g80u.susp_keys++;
        }
        const uint8_t need = (USBD1.status & G80_USB_STATUS_REMOTE_WAKEUP) ? G80_SUSP_KEY_CALLS_RW : G80_SUSP_KEY_CALLS;
        if (g80u.susp_keys >= need && g80_usb_restart(G80_SUSP_RESTART_GAP)) {
            g80u.susp_keys = 0; /* the state is READY now: the loop ends after this call */
        }
    }
    if (g80_wdt_running && feed) {
        g80_wdt_feed();
    }
    suspend_power_down_user();
}

/* housekeeping (main loop, so never inside the suspend loop) */
static void g80_usb_task(void) {
    g80u.in_susp = false;
    if (g80u.susp_woke && timer_elapsed(g80u.susp_wake_t) >= G80_SUSP_WAKE_GIVEUP) {
        g80u.susp_woke = false; /* out of the loop for 3 s since the forced wake-up: it worked */
    }
    g80_host_task();
}

void suspend_wakeup_init_kb(void) {
    g80u.susp_live = 0;
    g80_host_seen();
    /* B3: QMK dropped the reports queued at the suspend and the LLD (patch 0002) disarmed the armed one,
     * so the host may still hold a key whose release never left (E1: a key repeating). Keys and mods
     * were just cleared by suspend_wakeup_init(): send the empty report again, past the "unchanged"
     * filter of send_keyboard_report() (which only refreshes the mods field here). */
    send_keyboard_report();
#    ifdef NKRO_ENABLE
    if (host_can_send_nkro() && keymap_config.nkro) {
        host_nkro_send(nkro_report);
    } else
#    endif
    {
        host_keyboard_send(keyboard_report);
    }
    suspend_wakeup_init_user();
}
#else
void suspend_power_down_kb(void) {
    /* USB suspend loop (platforms/chibios/suspend.c) does not run housekeeping. */
    if (g80_wdt_running) {
        g80_wdt_feed();
    }
    suspend_power_down_user();
}
#endif

void post_process_record_kb(uint16_t keycode, keyrecord_t *record) {
    /* Long actions (macros, send_string, VIA dynamic-keymap reset) run inside one key
     * event: feed once more when it finishes. */
    if (g80_wdt_running) {
        g80_wdt_feed();
    }
    post_process_record_user(keycode, record);
}

#ifdef G80_FEATURES
/* Debounced matrix after every scan: the idle countdown needs to know whether a key is down. */
void matrix_scan_kb(void) {
    g80_lpm_matrix_scan();
    matrix_scan_user();
}
#endif

bool process_record_kb(uint16_t keycode, keyrecord_t *record) {
    if (g80_wdt_running) {
        g80_wdt_feed();
    }
    if (!process_record_user(keycode, record)) {
        return false;
    }
#ifdef G80_FEATURES
    if (!g80_features_process_record(keycode, record)) {
        return false;
    }
#    if defined(VIA_ENABLE) && defined(DYNAMIC_KEYMAP_ENABLE)
    if (keycode >= QK_MACRO_0 && keycode <= QK_MACRO_15) { /* before QMK's player (via.c): F-2 */
        if (record->event.pressed) {
            g80_macro_send((uint8_t)(keycode - QK_MACRO_0));
        }
        return false;
    }
#    endif
#endif
    switch (keycode) {
        case G80_SBOOT:
            if (record->event.pressed && (get_mods() & MOD_BIT(KC_RSFT))) {
                reset_keyboard(); /* -> bootloader_jump() */
            }
            return false;
        default:
            return true;
    }
}

#ifdef VIA_ENABLE
/* Stock HFD updater magic (per stock updater v1.10). Accepted only as the first
 * 8 bytes of a VIA raw HID packet; no stock command id starts with 0xAA.
 * SEC-1: any host program can send it, and the ROM ISP then accepts any firmware, so it is honoured
 * only while the Fn key is physically held (debounced matrix, Fn position of the PCB, not the
 * keymap); otherwise the packet goes on to VIA (answered id_unhandled). The physical ISP paths
 * (Esc / P at plug-in, Fn+RShift+Esc, bootmagic) are not affected. */
static const uint8_t g80_isp_magic[8] = {0xAA, 0x42, 0x89, 0x5A, 0xFF, 0x71, 0x62, 0xCC};
#    define G80_FN_ROW 5
#    define G80_FN_COL 11

bool via_command_kb(uint8_t *data, uint8_t length) {
    if (g80_wdt_running) {
        g80_wdt_feed(); /* one feed per VIA command */
    }
    if (length >= sizeof(g80_isp_magic) && memcmp(data, g80_isp_magic, sizeof(g80_isp_magic)) == 0 && (matrix_get_row(G80_FN_ROW) & ((matrix_row_t)1 << G80_FN_COL))) {
        reset_keyboard();
        return true;
    }
#    ifdef G80_FEATURES
    return g80_via_command(data, length); /* no flash write in the RAW HID handler (g80_via.c) */
#    else
    return false;
#    endif
}
#endif
