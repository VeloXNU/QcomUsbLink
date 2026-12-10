/* SPDX-License-Identifier: MIT */
#include "nt01_sm8650.h"
#include "qul_hal.h"
#include "qul_ucsi.h"
#include "qul_dwc3.h"
#include "qul_handoff.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

struct mock_hw {
    uint32_t gctl;
    uint32_t dcfg;
    uint32_t dctl;
    uint32_t dsts;
    uint32_t devten;
    uint32_t dalepena;
    uint32_t gevntadrlo;
    uint32_t gevntadrhi;
    uint32_t gevntsiz;
    uint32_t gevntcount;
    uint32_t qscratch_hs;
    uint32_t qscratch_ss;
    uint32_t qscratch_cfg;
    uint32_t depcmd[6];
    uint32_t depcmdpar0[6];
    uint32_t depcmdpar1[6];
    uint32_t depcmdpar2[6];
    uint32_t qmp_regs[0x2000 / 4];
    uint32_t eusb2_regs[0x200 / 4];
    uint8_t spmi_repeater[256];
    int rail_votes;
    int xo_voted;
    int smmu_mapped;
    int ios_attached;
    int tap_received;
    struct qul_dwc3_dma_arena *dma;
    uint32_t evt_write_idx;
};

static uint32_t mock_read32(void *cookie, uint64_t addr)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    const struct qul_board_config *cfg = &qul_board_nt01_sm8650;

    if (addr >= cfg->gcc_base && addr < cfg->gcc_base + 0x200000u) {
        uint32_t off = (uint32_t)(addr - cfg->gcc_base);
        if (off == cfg->gcc_gdsc_usb || off == cfg->gcc_gdsc_phy)
            return 0x80000000u; /* PWR_ON */
        return 0u; /* branch / rcg ready */
    }
    if (addr >= cfg->hs_phy_base && addr < cfg->hs_phy_base + 0x200u) {
        return hw->eusb2_regs[(addr - cfg->hs_phy_base) / 4u];
    }
    if (addr >= cfg->ss_phy_base && addr < cfg->ss_phy_base + 0x2000u) {
        uint32_t off = (uint32_t)(addr - cfg->ss_phy_base);
        if (off == 0x1c14u) return 0u; /* PCS status bit 6 clear = ready */
        return hw->qmp_regs[off / 4u];
    }
    if (addr >= cfg->dwc3_base && addr < cfg->dwc3_base + 0x100000u) {
        uint32_t off = (uint32_t)(addr - cfg->dwc3_base);
        if (off == 0xc110u) return hw->gctl;
        if (off == 0xc120u) return 0x33323030u; /* DWC32 3.20a */
        if (off == 0xc140u) return 0x40204048u;
        if (off == 0xc14cu) return (16u << 12) | (8u << 18) | 1u; /* SS capable, 16 eps, 8 IN */
        if (off == 0xc15cu) return 0u;
        if (off == 0xc400u) return hw->gevntadrlo;
        if (off == 0xc404u) return hw->gevntadrhi;
        if (off == 0xc408u) return hw->gevntsiz;
        if (off == 0xc40cu) return hw->gevntcount;
        if (off == 0xc700u) return hw->dcfg;
        if (off == 0xc704u) return hw->dctl;
        if (off == 0xc708u) return hw->devten;
        if (off == 0xc70cu) return hw->dsts;
        if (off == 0xc720u) return hw->dalepena;
        if (off >= 0xc800u && off < 0xc860u) {
            uint32_t ep = (off - 0xc800u) / 0x10u;
            uint32_t reg = (off - 0xc800u) % 0x10u;
            if (reg == 0x0cu) return hw->depcmd[ep];
        }
        if (off == cfg->qscratch_offset + 0x08u) return hw->qscratch_cfg;
        if (off == cfg->qscratch_offset + 0x10u) return hw->qscratch_hs;
        if (off == cfg->qscratch_offset + 0x30u) return hw->qscratch_ss;
    }
    return 0u;
}

static void mock_write32(void *cookie, uint64_t addr, uint32_t val)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    const struct qul_board_config *cfg = &qul_board_nt01_sm8650;

    if (addr >= cfg->hs_phy_base && addr < cfg->hs_phy_base + 0x200u) {
        hw->eusb2_regs[(addr - cfg->hs_phy_base) / 4u] = val;
        return;
    }
    if (addr >= cfg->ss_phy_base && addr < cfg->ss_phy_base + 0x2000u) {
        hw->qmp_regs[(addr - cfg->ss_phy_base) / 4u] = val;
        return;
    }
    if (addr >= cfg->dwc3_base && addr < cfg->dwc3_base + 0x100000u) {
        uint32_t off = (uint32_t)(addr - cfg->dwc3_base);
        if (off == 0xc110u) hw->gctl = val;
        else if (off == 0xc400u) hw->gevntadrlo = val;
        else if (off == 0xc404u) hw->gevntadrhi = val;
        else if (off == 0xc408u) hw->gevntsiz = val;
        else if (off == 0xc40cu) hw->gevntcount = (hw->gevntcount >= val) ? (hw->gevntcount - val) : 0u;
        else if (off == 0xc700u) hw->dcfg = val;
        else if (off == 0xc704u) {
            hw->dctl = val & ~(1u << 30); /* CSFTRST clears immediately */
            if (!(val & (1u << 31))) hw->dsts |= (1u << 22); /* DEVCTRLHLT */
            else hw->dsts &= ~(1u << 22);
        }
        else if (off == 0xc708u) hw->devten = val;
        else if (off == 0xc720u) hw->dalepena = val;
        else if (off >= 0xc800u && off < 0xc860u) {
            uint32_t ep = (off - 0xc800u) / 0x10u;
            uint32_t reg = (off - 0xc800u) % 0x10u;
            if (reg == 0x00u) hw->depcmdpar2[ep] = val;
            else if (reg == 0x04u) hw->depcmdpar1[ep] = val;
            else if (reg == 0x08u) hw->depcmdpar0[ep] = val;
            else if (reg == 0x0cu) hw->depcmd[ep] = (val & ~(1u << 10)) | ((ep + 1u) << 16);
        }
        else if (off == cfg->qscratch_offset + 0x08u) hw->qscratch_cfg = val;
        else if (off == cfg->qscratch_offset + 0x10u) hw->qscratch_hs = val;
        else if (off == cfg->qscratch_offset + 0x30u) hw->qscratch_ss = val;
    }
}

static int mock_spmi_read8(void *cookie, uint8_t sid, uint16_t addr, uint8_t *out)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    assert(sid == 7u);
    if ((addr & 0xffu) == 0x08u) {
        *out = 0x80u; /* repeater ready */
        return 1;
    }
    *out = hw->spmi_repeater[addr & 0xffu];
    return 1;
}

static int mock_spmi_write8(void *cookie, uint8_t sid, uint16_t addr, uint8_t val)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    assert(sid == 7u);
    hw->spmi_repeater[addr & 0xffu] = val;
    return 1;
}

static int mock_vote_rail(void *cookie, const char *name, uint32_t mv)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    (void)name;
    assert(mv > 0u);
    hw->rail_votes++;
    return 1;
}

static int mock_vote_xo(void *cookie, uint32_t lvl)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    (void)lvl;
    hw->xo_voted++;
    return 1;
}

static int mock_smmu_map(void *cookie, uint64_t smmu_base, uint32_t sid)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    assert(smmu_base == UINT64_C(0x15000000));
    assert(sid == 0x40u);
    hw->smmu_mapped = 1;
    return 1;
}

static void push_evt(struct mock_hw *hw, uint32_t evt)
{
    hw->dma->event_ring[hw->evt_write_idx] = evt;
    hw->evt_write_idx = (hw->evt_write_idx + 1u) % (QUL_DWC3_EVT_BYTES / 4u);
    hw->gevntcount += 4u;
}

static int on_ios_attach_cb(void *cookie, const struct qul_hal_state *hal)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    assert(hal->initialized == 1u);
    hw->ios_attached = 1;
    return 1;
}

static int on_input_cb(void *cookie, const struct qul_input_packet *pkt)
{
    struct mock_hw *hw = (struct mock_hw *)cookie;
    assert(pkt->type == QUL_INPUT_SWIPE);
    assert(pkt->x0 == 900u && pkt->y0 == 1440u);
    hw->tap_received = 1;
    return 1;
}

int main(void)
{
    static struct qul_dwc3_dma_arena dma;
    static uint8_t arena_mem[128u * 1024u];
    struct mock_hw hw;
    memset(&hw, 0, sizeof(hw));
    hw.dma = &dma;
    hw.dsts = 4u; /* SuperSpeed connect */

    struct qul_platform_ops ops = {
        .cookie = &hw,
        .read32 = mock_read32,
        .write32 = mock_write32,
        .spmi_read8 = mock_spmi_read8,
        .spmi_write8 = mock_spmi_write8,
        .rpmh_vote_rail = mock_vote_rail,
        .rpmh_vote_xo = mock_vote_xo,
        .smmu_map_wb_ish = mock_smmu_map,
        .delay_us = NULL,
        .barrier = NULL
    };

    QulArena arena;
    assert(qul_arena_init(&arena, arena_mem, sizeof(arena_mem), 0x1234u, 8192u, 32768u, 32768u));

    struct qul_dwc3_identity id = {0x1209u, 0x316eu, "QcomUsbLink", "NT01 Debug", "QUL-NT01"};
    struct qul_handoff_callbacks cbs = {
        .cookie = &hw,
        .on_ios_attach = on_ios_attach_cb,
        .on_input = on_input_cb,
        .on_snap_request = NULL,
        .on_reboot = NULL
    };

    struct qul_runtime rt;
    assert(qul_runtime_init(&rt, QUL_MODE_HANDOFF, &qul_board_nt01_sm8650, &ops,
                            &dma, (uint64_t)(uintptr_t)&dma, &arena, &id, &cbs));
    assert(hw.rail_votes == 5 && hw.xo_voted == 1 && hw.smmu_mapped == 1);
    assert(rt.hal.last_stage == QUL_STAGE_READY);
    assert(rt.hal.superspeed_ready == 1u);
    assert(rt.dwc3.irq_enabled == 1u);

    /* Simulate SuperSpeed ConnectDone -> SetConfiguration(1) -> SetControlLineState(DTR=1) */
    push_evt(&hw, 1u | (2u << 8)); /* DEVT CONNECTDONE */
    assert(qul_dwc3_irq(&rt.dwc3) == 1);
    assert(rt.dwc3.speed == QUL_SPEED_SS && rt.dwc3.max_packet == 1024u);

    /* SET_CONFIGURATION(1) */
    const uint8_t set_cfg[8] = {0x00u, 0x09u, 0x01u, 0x00u, 0x00u, 0x00u, 0x00u, 0x00u};
    memcpy(dma.setup_pkt, set_cfg, 8u);
    push_evt(&hw, (0u << 1) | (1u << 6)); /* EP0_OUT XFERCOMPLETE */
    push_evt(&hw, (1u << 1) | (1u << 6)); /* EP0_IN status XFERCOMPLETE */
    assert(qul_dwc3_irq(&rt.dwc3) == 2);
    assert(rt.dwc3.configured == 1u);

    /* SET_CONTROL_LINE_STATE(DTR=1) */
    const uint8_t set_dtr[8] = {0x21u, 0x22u, 0x01u, 0x00u, 0x00u, 0x00u, 0x00u, 0x00u};
    memcpy(dma.setup_pkt, set_dtr, 8u);
    push_evt(&hw, (0u << 1) | (1u << 6));
    push_evt(&hw, (1u << 1) | (1u << 6));
    assert(qul_dwc3_irq(&rt.dwc3) == 2);
    assert(qul_dwc3_ready(&rt.dwc3) == 1);

    /* Inject binary tap packet via Bulk OUT slot 0 */
    uint8_t tap_wire[32];
    uint8_t tap_pay[16] = {QUL_INPUT_SWIPE, 1, 1, 0};
    qul_put_le16(tap_pay + 4, 900u);
    qul_put_le16(tap_pay + 6, 1440u);
    qul_put_le16(tap_pay + 8, 900u);
    qul_put_le16(tap_pay + 10, 1440u);
    qul_put_le16(tap_pay + 12, 6u);
    size_t tap_len = qul_mux_encode_frame(tap_wire, sizeof(tap_wire),
                                          QUL_CH_INPUT, QUL_FLAG_URGENT, 1u, tap_pay, 16u);
    memcpy(&dma.rx_bufs[0][0], tap_wire, tap_len);
    dma.rx_trbs[0].size = QUL_DWC3_RX_SLOT_BYTES - (uint32_t)tap_len;
    dma.rx_trbs[0].ctrl &= ~1u; /* clear HWO */
    push_evt(&hw, (4u << 1) | (1u << 6)); /* EP_OUT XFERCOMPLETE */

    /* Write logs & tick */
    qul_kern_log_write(&rt.logs, 2u, 5000u, 1u, "DWC3 ready", 10u);
    size_t sent = qul_runtime_tick(&rt);
    assert(sent > 0u);
    assert(hw.tap_received == 1);

    /* Simulate HW completing TX TRBs before handoff drain */
    for (uint32_t i = 0u; i < QUL_DWC3_TX_SLOTS; ++i)
        dma.tx_trbs[i].ctrl &= ~1u;

    assert(qul_runtime_handoff_to_ios(&rt, 1u) == 1);
    assert(rt.state == QUL_STATE_IOS_ACTIVE);
    assert(hw.ios_attached == 1);
    assert(rt.dwc3.running == 0u);

    /* Test UCSI parser */
    struct qul_ucsi_status ucsi;
    qul_ucsi_init(&ucsi);
    uint8_t ucsi_host[8] = {0x02u, 0x00u, 0x20u, 0x00u}; /* connected=1, ptype=1 (DFP -> Device) */
    assert(qul_ucsi_update_connector(&ucsi, 0u, ucsi_host, sizeof(ucsi_host), 1) == 1);
    assert(ucsi.connected == 1u && ucsi.role == QUL_ROLE_DEVICE && ucsi.orientation == QUL_ORIENT_FLIPPED);

    uint8_t ucsi_periph[8] = {0x02u, 0x00u, 0x42u, 0x00u}; /* connected=1, ptype=2 (UFP -> Host) */
    assert(qul_ucsi_update_connector(&ucsi, 0u, ucsi_periph, sizeof(ucsi_periph), 0) == 1);
    assert(ucsi.role == QUL_ROLE_HOST && ucsi.orientation == QUL_ORIENT_NORMAL);

    puts("PASS test_dwc3_hal");
    return 0;
}
