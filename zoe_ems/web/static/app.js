"use strict";

const $ = id => document.getElementById(id);
const number = new Intl.NumberFormat("vi-VN", { maximumFractionDigits: 3 });
const clock = new Intl.DateTimeFormat("vi-VN", { timeStyle: "medium" });
const dash = "—";
const intervalMs = 750;

const devices = [
  ["PCS", "pcs", [
    ["Status", "status", "", value => ({0: "0 · Stopped", 1: "1 · Running", 2: "2 · Fault"})[value] ?? String(value)],
    ["G2", "g2", "W"], ["G4", "g4", "W"], ["P_AC", "p_ac", "W"], ["P_DC", "p_dc", "W"],
    ["V_DC", "pack_v", "V"], ["I_DC", "pack_i", "A"], ["Command echo", "command_echo", ""],
  ]],
  ["BMS", "bms", [
    ["SOC", "soc", "%"], ["Cho sạc", "allow_charge", "", yesNo], ["Cho xả", "allow_discharge", "", yesNo],
    ["Trip", "trip", "", trip], ["Giới hạn sạc", "limit_charge", "W"], ["Giới hạn xả", "limit_discharge", "W"],
    ["Cell thấp nhất", "min_cell", "V"], ["Cell cao nhất", "max_cell", "V"],
    ["Nhiệt độ thấp", "min_temp", "°C"], ["Nhiệt độ cao", "temp", "°C"],
  ]],
  ["Meter · ADW300", "meter", [
    ["P_GRID", "p_grid", "W"], ["SAMPLE_SEQ", "sequence", ""],
    ["Dấu công suất", "sign_ok", "", value => value ? "Đúng" : "Sai"],
  ]],
  ["DI · Bảo vệ", "di", [
    ["Cháy", "fire", "", trip], ["Khí", "gas", "", trip], ["Ngập", "flood", "", trip], ["MCCB", "mccb", "", trip],
  ]],
];
const modeForm = $("mode-form");
const grantForm = $("grant-form");
const setForm = $("set-form");
const controls = document.querySelectorAll(".operations button, .operations input, .operations select");
let online = false;
let busy = false;
let stopGeneration = 0;
let polling = false;
let mutationVersion = 0;
let firstStatus = true;
let lease = null;
let leaseSource = null;
// Held SET_P: re-sent by this tab before its TTL runs out. Closing the tab = dead-man stop after one TTL.
let hold = null;
let holdSending = false;
// M2 login: the session is an HttpOnly cookie; the page only knows the user name and role.
const roles = {viewer: 0, operator: 1, engineer: 2, admin: 3};
let me = null;
let selectedVersion = null;

function yesNo(value) { return value ? "Có" : "Không"; }
function trip(value) { return value ? "TRIP" : "Bình thường"; }

function format(value, unit = "") {
  if (value === null || value === undefined) return dash;
  const formatted = typeof value === "number" ? number.format(value) : String(value);
  return unit ? formatted + " " + unit : formatted;
}

function node(tag, text, cssClass) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (cssClass) element.className = cssClass;
  return element;
}

function fields(container, definitions) {
  return definitions.map(([label, read, wide]) => {
    const cell = node("div", undefined, wide ? "wide" : undefined);
    const value = node("dd", dash);
    cell.append(node("dt", label), value);
    container.append(cell);
    return {value, read};
  });
}

const resultFields = fields($("result-grid"), [
  ["Thao tác", data => format(data.action)],
  ["ACK", data => data.ack === undefined ? dash : yesNo(data.ack)],
  ["G2 đọc lại", data => format(data.g2, "W")],
  ["G4 đọc lại", data => format(data.g4, "W")],
  ["Công suất đo", data => format(data.actual_w, "W")],
]);
const healthFields = fields($("health-grid"), [
  ["CPU", data => format(data.health?.cpu_pct, "%")],
  ["RAM / 200 MiB", data => format(data.health?.memory_mib, "MiB")],
  ["Nhiệt độ CPU", data => format(data.health?.temperature_c, "°C")],
  ["Đĩa trống", data => format(data.health?.disk_free_mib, "MiB")],
  ["Cycles", data => format(data.cycles)],
  ["Missed Cycles", data => format(data.missed_cycles)],
  ["Lateness tối đa", data => format(data.max_cycle_lateness_ms, "ms")],
  ["Lỗi đọc PCS/BMS/DI/Meter", data => data.poll_errors
    ? ["pcs", "bms", "di", "meter"].map(name => data.poll_errors[name] ?? 0).join(" / ") : dash],
  ["KEEPALIVE mất (không FAULT)", data => format(data.keepalive_lost)],
  ["Kết nối TCP PCS/BMS/DI", data => data.connects
    ? ["pcs", "bms", "di"].map(name => data.connects[name] ?? 0).join(" / ") : dash],
  ["Database", data => format(data.health?.database_mib, "MiB")],
  ["Đồng hồ NTP", data => data.health?.clock_synced === undefined || data.health?.clock_synced === null ? dash
    : data.health.clock_synced ? "Đã đồng bộ" : "CHƯA đồng bộ · bỏ qua lịch"],
  ["Audit (dòng / đã dọn)", data => data.storage?.audit_rows === undefined ? "chờ lần dọn đầu"
    : data.storage.audit_rows + " / " + data.storage.audit_removed],
  ["Lỗi đọc đơn lẻ", data => data.tolerate_poll_errors === undefined ? dash
    : data.tolerate_poll_errors ? `Bỏ qua (bench), FAULT khi đang chạy nếu dữ liệu cũ > ${String(data.limits?.device_age_s ?? "?").replace(".", ",")} s`
    : "FAULT ngay khi đang chạy", true],
]);

function buildChannels() {
  const groups = $("channel-groups");
  return devices.flatMap(([name, device, rows]) => {
    const panel = node("section", undefined, "panel");
    const table = node("table", undefined, "device-table");
    table.setAttribute("aria-label", name);
    const head = table.createTHead().insertRow();
    ["Kênh", "Giá trị", "Chất lượng"].forEach(label => {
      const title = node("th", label);
      title.scope = "col";
      head.append(title);
    });
    const body = table.createTBody();
    panel.append(node("h3", name), table);
    groups.append(panel);
    return rows.map(([label, key, unit, display]) => {
      const row = body.insertRow();
      const title = node("th", label);
      title.scope = "row";
      row.append(title);
      const value = row.insertCell();
      const diagnostics = row.insertCell();
      const quality = node("span", dash, "badge");
      const age = node("span", dash, "age");
      diagnostics.append(quality, age);
      value.textContent = dash;
      return {key: device + "." + key, unit, display, value, quality, age};
    });
  });
}

const channelRows = buildChannels();

const ruleNames = {
  manual: "Manual · lệnh tay", schedule: "Schedule · theo lịch", peak_shaving: "Peak shaving · cắt đỉnh",
  idle: "Không đề xuất", no_data: "Thiếu dữ liệu meter/PCS", no_soc: "Thiếu SOC · đề xuất 0 W",
};
const reasonNames = {
  BMS_DISCHARGE_LIMIT: "Giới hạn xả của BMS", BMS_CHARGE_LIMIT: "Giới hạn sạc của BMS",
  CURRENT_LIMIT: "Giới hạn dòng pack", BMS_DISCHARGE_FORBIDDEN: "BMS cấm xả", BMS_CHARGE_FORBIDDEN: "BMS cấm sạc",
  SOC_MIN: "SOC chạm mức tối thiểu", SOC_MAX: "SOC chạm mức tối đa", BACKFLOW_REF: "Chống phát ngược lưới",
};
const faultNames = {
  DI_FIRE: "DI báo cháy", DI_GAS: "DI báo khí", DI_FLOOD: "DI báo ngập", DI_MCCB: "MCCB tác động",
  PCS_DATA_INVALID: "Mất/lỗi dữ liệu PCS", BMS_DATA_INVALID: "Mất/lỗi dữ liệu BMS",
  METER_DATA_INVALID: "Mất/lỗi dữ liệu đồng hồ", DI_DATA_INVALID: "Mất/lỗi dữ liệu DI",
  DEVICE_TRIP: "PCS/BMS báo trip", METERSIGN: "Sai dấu công suất đồng hồ", BACKFLOW: "Phát ngược lưới",
  PACK_VOLTAGE: "Điện áp pack ngoài ngưỡng", PACK_CURRENT: "Dòng pack quá ngưỡng",
  CELL_VOLTAGE: "Điện áp cell ngoài ngưỡng", BATTERY_TEMPERATURE: "Nhiệt độ pin ngoài ngưỡng",
  SOC_INVALID: "SOC không hợp lệ", N_MAG_SIGN: "N-mag: sai dấu P và V·I", N_MAG_SIZE: "N-mag: lệch độ lớn P và V·I",
  PCS_POWER_SIGN: "Sai dấu P_AC/P_DC", APPLIED_POWER_OUTSIDE_ENVELOPE: "Công suất PCS vượt miền cho phép",
  PCS_STOPPED_UNEXPECTEDLY: "PCS tự dừng ngoài lệnh", PCS_READBACK_MISMATCH: "PCS đọc lại không khớp lệnh",
  PCS_COMMAND_UNKNOWN: "Không rõ PCS đã nhận lệnh", GUARD_LINK_LOST: "Mất liên lạc Guard",
  GUARD_TRIPPED: "Guard đã cắt DO3", DISK_LOW: "Đĩa sắp đầy", STORAGE_FAILURE: "Lỗi ghi SQLite",
  STORAGE_HEALTH_UNKNOWN: "Không đọc được trạng thái đĩa", CABINET_TEMPERATURE: "Tủ quá nhiệt",
};
const alarmNames = {
  FAULT: "FAULT", SOC_LOW: "SOC thấp", SOC_HIGH: "SOC cao", BATTERY_TEMP_HIGH: "Pin nóng",
  HVAC_DATA_LOST: "Mất dữ liệu làm mát", CABINET_TEMP_TRIP: "Tủ quá nhiệt (cắt)", CABINET_TEMP_HIGH: "Tủ nóng",
  HUMIDITY_HIGH: "Độ ẩm cao", HVAC_FAULT: "Làm mát / hút ẩm lỗi",
};
const eventNames = {
  core_boot: "Core khởi động", fault: "FAULT", fault_reset: "Reset FAULT", mode: "Đổi chế độ",
  lease_granted: "Cấp lease", stop_requested: "Yêu cầu STOP", enable: "Enable", enable_requested: "Yêu cầu Enable",
  lease_renewed: "Gia hạn lease", derate: "L3 hạ công suất đang chạy",
  manual_request: "SET_P tay", manual_rejected: "SET_P bị từ chối", pcs_result: "Kết quả ghi PCS", operator: "Thao tác",
  alarm_raised: "Cảnh báo", alarm_cleared: "Hết cảnh báo", hvac_command: "Lệnh làm mát/hút ẩm",
  unit_failed: "Dịch vụ lỗi", login: "Đăng nhập", login_failed: "Đăng nhập sai", config_applied: "Cấu hình đang chạy",
  config_draft: "Nháp cấu hình", config_approved: "Duyệt cấu hình", config_rejected: "Từ chối cấu hình",
  config_apply_requested: "Áp dụng cấu hình", config_adopted: "Nhận cấu hình /etc", schedule_changed: "Đổi lịch",
  update_requested: "Yêu cầu cập nhật", update_result: "Kết quả cập nhật",
};
const modeHints = {
  AUTO: "Strategy tự chạy (lịch / cắt đỉnh). Không cần lease.",
  LOCAL: "Lease LOCAL → Enable → SET_P.",
  REMOTE: "Cloud / ems-station điều khiển qua lease REMOTE.",
  MAINTENANCE: "Khóa mọi điểm đặt.",
};

function stageFields(id, rows) { return fields($(id), rows); }
const strategyFields = stageFields("strategy-grid", [
  ["Mục tiêu", data => format(data.strategy?.target_w, "W")],
  ["Sau ramp", data => format(data.strategy?.proposed_w, "W")],
  ["Ngưỡng cắt đỉnh", data => format(data.strategy?.peak_target_w, "W")],
  ["Ramp / chu kỳ", data => format(data.strategy?.ramp_w_per_cycle, "W")],
  ["Khung lịch", data => format(data.strategy?.schedule_windows)],
  ["Nạp lại khi tải thấp", data => data.strategy?.recharge === undefined ? dash : yesNo(data.strategy.recharge)],
  ["Giảm mềm gần SOC min/max", data => data.strategy?.soc_taper_pct === undefined ? dash : data.strategy.soc_taper_pct + " %"],
]);
const safetyFields = stageFields("safety-grid", [
  ["Nguồn", data => format(data.decision?.source)],
  ["Yêu cầu", data => format(data.decision?.requested_w, "W")],
  ["Được duyệt", data => format(data.decision?.approved_w, "W")],
  ["SOC min / max", data => data.limits ? data.limits.min_soc + " / " + data.limits.max_soc + " %" : dash],
]);
const arbiterFields = stageFields("arbiter-grid", [
  ["Lease", data => format(data.lease_source)],
  ["Lệnh cuối", data => format(data.last_result?.action)],
  ["Kết quả", data => format(data.last_result?.result)],
  ["Đã gửi", data => format(data.last_result?.sent_w, "W")],
]);
const guardFields = stageFields("guard-grid", [
  ["Core Enable", data => data.enabled === undefined ? dash : yesNo(data.enabled)],
  ["PCS", data => data.started === undefined ? dash : data.started ? "Running" : "Stopped"],
]);

function renderArchitecture(data) {
  const strategy = data.strategy;
  const suffixes = {soc_taper: "giảm mềm theo SOC", clock_unsynced: "đồng hồ chưa đồng bộ, bỏ qua lịch"};
  const ruleText = rule => rule.split("+").map((part, index) =>
    index === 0 ? ruleNames[part] ?? part : suffixes[part] ?? part).join(" · ");
  write("strategy-rule", strategy ? ruleText(strategy.rule) : dash,
    strategy?.rule === "no_data" ? "warn" : "");
  strategyFields.forEach(({value, read}) => { value.textContent = read(data); });

  const decision = data.decision ?? {};
  let verdict = dash, tone = "";
  if (data.fault) { verdict = "Từ chối · " + (faultNames[data.fault] ?? data.fault); tone = "bad"; }
  else if (decision.clamp_reason) { verdict = "Kẹp · " + (reasonNames[decision.clamp_reason] ?? decision.clamp_reason); tone = "warn"; }
  else if (decision.approved_w !== undefined) { verdict = "Cho qua nguyên lệnh"; tone = "good"; }
  else if (online) verdict = "Chưa có lệnh";
  write("safety-verdict", verdict, tone);
  safetyFields.forEach(({value, read}) => { value.textContent = read(data); });

  write("arbiter-state", data.mode ? data.mode + (data.enabled ? " · cho phép chạy" : " · đang khóa") : dash,
    data.enabled ? "good" : data.mode ? "warn" : "");
  arbiterFields.forEach(({value, read}) => { value.textContent = read(data); });

  write("guard-state", data.guard_armed === undefined ? dash : data.guard_armed ? "PERMIT · DO3 cho chạy" : "STOP · DO3 giữ dừng",
    data.guard_armed === undefined ? "" : data.guard_armed ? "good" : "warn");
  guardFields.forEach(({value, read}) => { value.textContent = read(data); });

  const soc = data.channels?.["bms.soc"]?.value;
  const limits = data.limits;
  write("soc-value", typeof soc === "number" ? number.format(soc) + " %" : dash);
  $("soc-fill").style.width = typeof soc === "number" ? Math.min(100, Math.max(0, soc)) + "%" : "0";
  $("soc-fill").dataset.tone = limits && typeof soc === "number" && (soc <= limits.min_soc || soc >= limits.max_soc) ? "warn" : "";
  $("soc-min").style.left = limits ? limits.min_soc + "%" : "-10px";
  $("soc-max").style.left = limits ? limits.max_soc + "%" : "-10px";

  write("mode-hint", modeHints[data.mode] ?? "");
  badge($("schedule-source"), strategy ? (strategy.schedule_source === "runtime" ? "Lịch tạm (Web)" : "Lịch từ site.yaml") : dash,
    strategy?.schedule_source === "runtime" ? "warn" : "");
  const manualUnused = data.mode === "AUTO" || data.mode === "MAINTENANCE";
  setForm.setAttribute("aria-disabled", String(manualUnused));
  $("presets").setAttribute("aria-disabled", String(manualUnused));
  const config = data.config;
  $("config-id").textContent = config ? "config " + Object.values(config).join(" · ") : dash;
}

function eventDetail(event) {
  return Object.entries(event).filter(([key]) => key !== "utc" && key !== "kind").map(([key, value]) => {
    const shown = value !== null && typeof value === "object" ? Object.values(value).join("/") : value;
    return key + "=" + (key === "reason" ? (faultNames[value] ?? value) : shown);
  }).join(" · ");
}

// AUTO schedule editor. The page sends compact [start, end, W] windows; Core validates them.
let scheduleDirty = false;
let scheduleLoaded = false;
const scheduleBody = $("schedule-body");

function toTime(minute) {
  const value = minute % 1440;
  return String(Math.floor(value / 60)).padStart(2, "0") + ":" + String(value % 60).padStart(2, "0");
}

function fromTime(text, isEnd) {
  const match = /^(\d{2}):(\d{2})$/.exec(text);
  if (!match) return NaN;
  const minute = Number(match[1]) * 60 + Number(match[2]);
  return isEnd && minute === 0 ? 1440 : minute;
}

function scheduleRow(start, end, power) {
  const row = scheduleBody.insertRow();
  const cells = [["time", toTime(start)], ["time", toTime(end)], ["number", String(power)]].map(([type, value]) => {
    const input = document.createElement("input");
    input.type = type;
    input.value = value;
    input.required = true;
    if (type === "number") { input.step = "1"; input.min = "-2000000"; input.max = "2000000"; }
    row.insertCell().append(input);
    return input;
  });
  cells[0].setAttribute("aria-label", "Giờ bắt đầu");
  cells[1].setAttribute("aria-label", "Giờ kết thúc (00:00 là hết ngày)");
  cells[2].setAttribute("aria-label", "Công suất W, dương xả, âm sạc");
  const remove = node("button", "Xóa", "button secondary");
  remove.type = "button";
  remove.addEventListener("click", () => { row.remove(); markSchedule(true); });
  row.insertCell().append(remove);
}

function markSchedule(dirty) {
  scheduleDirty = dirty;
  $("schedule-body").closest(".schedule-panel").dataset.dirty = String(dirty);
  $("schedule-empty").hidden = scheduleBody.rows.length > 0;
}

function showSchedule(schedule) {
  scheduleBody.replaceChildren();
  schedule.forEach(window => scheduleRow(window.start_minute, window.end_minute, window.power_w));
  scheduleLoaded = true;
  markSchedule(false);
}

function readSchedule() {
  return [...scheduleBody.rows].map(row => {
    const [start, end, power] = [...row.querySelectorAll("input")];
    return [fromTime(start.value, false), fromTime(end.value, true), power.valueAsNumber];
  });
}

scheduleBody.addEventListener("input", () => markSchedule(true));
$("schedule-add").addEventListener("click", () => {
  const last = [...scheduleBody.rows].at(-1)?.querySelectorAll("input")[1].value;
  const start = last ? fromTime(last, false) % 1440 : 0;
  scheduleRow(start, Math.min(start + 60, 1440), 0);
  markSchedule(true);
});
$("schedule-reload").addEventListener("click", () => { scheduleLoaded = false; markSchedule(false); void pollEvents(); });
$("schedule-apply").addEventListener("click", () => {
  const windows = readSchedule();
  if (windows.some(window => window.some(value => !Number.isInteger(value)))) {
    feedback("Lịch chưa hợp lệ: điền đủ giờ bắt đầu, giờ kết thúc và công suất là số nguyên (W).", "error");
    return;
  }
  void submit("schedule", {windows}).then(() => { if (!scheduleDirty) scheduleLoaded = false; });
});

let eventsPolling = false;
async function pollEvents() {
  if (eventsPolling || !online) return;
  eventsPolling = true;
  try {
    const data = await api("events");
    if (!data.ok) return;
    if (!scheduleDirty && !scheduleLoaded) showSchedule(data.schedule);
    const body = $("events-body");
    body.replaceChildren(...data.events.map(event => {
      const row = document.createElement("tr");
      row.append(node("td", clock.format(new Date(event.utc * 1000))),
        node("td", eventNames[event.kind] ?? event.kind), node("td", eventDetail(event)));
      return row;
    }));
  } catch {
    // Status polling reports connectivity; events are best effort.
  } finally {
    eventsPolling = false;
  }
}

function write(id, value, tone = "") {
  const element = $(id);
  element.textContent = value;
  element.dataset.tone = tone;
}

function badge(element, text, tone = "") {
  element.className = tone ? "badge " + tone : "badge";
  element.textContent = text;
}

function flag(id, value, active, inactive) {
  write(id, value === undefined ? dash : value ? active : inactive,
    value === undefined ? "" : value ? "good" : "warn");
}

function kw(value) {
  return typeof value === "number" ? number.format(Math.round(value / 100) / 10) + " kW" : dash;
}

// Sơ đồ dòng công suất: lưới (+ mua), PCS (+ xả), tải = lưới + PCS. Mũi tên chạy theo chiều dòng điện.
function renderFlow(data) {
  const grid = data.channels?.["meter.p_grid"]?.value;
  const pcs = data.channels?.["pcs.p_ac"]?.value;
  const soc = data.channels?.["bms.soc"]?.value;
  const has = v => typeof v === "number";
  const load = has(grid) && has(pcs) ? grid + pcs : undefined;
  const line = (id, value, forward) => {
    const el = $(id);
    const on = has(value) && Math.abs(value) >= 100;
    el.dataset.state = !on ? "idle" : (value > 0) === forward ? "fwd" : "rev";
  };
  line("pf-grid", grid, true);    // vẽ từ lưới → nút giữa
  line("pf-load", load, true);    // nút giữa → tải
  line("pf-batt", pcs, false);    // nút giữa → pin; xả (+) là chiều ngược
  $("pf-batt").dataset.tone = has(pcs) && pcs >= 100 ? "dis" : has(pcs) && pcs <= -100 ? "chg" : "";
  $("pf-grid-v").textContent = kw(grid);
  $("pf-load-v").textContent = kw(load);
  $("pf-batt-v").textContent = kw(pcs);
  $("pf-soc-v").textContent = has(soc) ? Math.round(soc) + "%" : dash;
  $("pf-soc").style.strokeDasharray = has(soc) ? `${Math.min(100, Math.max(0, soc))} 100` : "0 100";
  $("pf-soc").dataset.tone = has(soc) && data.limits && (soc <= data.limits.min_soc || soc >= data.limits.max_soc) ? "warn" : "";
  $("pf-note").textContent = !has(pcs) ? "Chưa có dữ liệu PCS" : pcs >= 100 ? "Pin đang xả, cấp cho tải"
    : pcs <= -100 ? "Pin đang sạc" : "Pin đang nghỉ";
}

function renderExtras(data) {
  renderFlow(data);
  const grid = data.channels?.["meter.p_grid"]?.value;
  write("grid-value", kw(grid), typeof grid === "number" && grid < 0 ? "bad" : "");
  const alarms = data.alarms ?? [];
  badge($("alarm-count"), String(alarms.length),
    alarms.some(a => a.level === "critical") ? "bad" : alarms.length ? "warn" : "good");
  $("alarms").replaceChildren(...(alarms.length ? alarms.map(alarm => {
    const item = node("li");
    item.dataset.level = alarm.level;
    item.append(node("b", alarmNames[alarm.code] ?? alarm.code),
      node("span", alarm.code === "FAULT" ? (faultNames[alarm.detail] ?? alarm.detail) : alarm.detail),
      node("small", clock.format(new Date(alarm.since * 1000))));
    return item;
  }) : [node("li", "Không có cảnh báo", "muted")]));
  const hvac = data.hvac;
  const onOff = value => value === null || value === undefined ? dash : value ? "BẬT" : "tắt";
  write("hvac-temp", hvac ? format(hvac.temp, "°C") : "—");
  write("hvac-hum", hvac ? format(hvac.humidity, "%") : "—");
  write("hvac-cool", hvac ? onOff(hvac.cooling) : "—", hvac?.cooling ? "good" : "");
  write("hvac-dehum", hvac ? onOff(hvac.dehum) : "—", hvac?.dehum ? "good" : "");
  const waiver = data.guard_waiver;
  $("waiver").hidden = !waiver;
  if (waiver) $("waiver").textContent = `Guard chạy WAIVER bench (DO3 không nối dây thật) · ${waiver.reason} · hết hạn ${waiver.expires}`;
}

function render(data) {
  renderExtras(data);
  write("mode-value", format(data.mode));
  flag("enabled-value", data.enabled, "Bật", "Khóa");
  flag("guard-value", data.guard_armed, "Armed", "Disarmed");
  flag("reconciled-value", data.reconciled, "Đã đối chiếu", "Chờ đối chiếu");
  flag("started-value", data.started, "Running", "Stopped");
  write("fault-value", data.fault ? (faultNames[data.fault] ?? data.fault) : online ? "Không" : dash,
    data.fault ? "bad" : online ? "good" : "");
  write("nmag-value", data.nmag === undefined ? dash : data.nmag ? "Bất thường" : "Bình thường",
    data.nmag === undefined ? "" : data.nmag ? "bad" : "good");
  const result = data.last_result ?? {};
  write("requested-power", kw(result.requested_w));
  write("sent-power", kw(result.sent_w));
  const resultTone = {CONFIRMED: "good", UNKNOWN: "warn", COMMAND_FAILED: "bad", DISCARDED_BEFORE_SEND: "warn"};
  badge($("command-result"), format(result.result), resultTone[result.result]);
  resultFields.forEach(({value, read}) => { value.textContent = read(result); });
  healthFields.forEach(({value, read}) => { value.textContent = read(data); });
  badge($("reduced"), data.reduced === undefined ? dash : data.reduced ? "Đang giảm tải" : "Tải bình thường",
    data.reduced === undefined ? "" : data.reduced ? "warn" : "good");

  const classes = {GOOD: "good", STALE: "warn", BAD: "bad"};
  channelRows.forEach(row => {
    const channel = data.channels?.[row.key];
    row.value.textContent = channel?.value != null && row.display ? row.display(channel.value) : format(channel?.value, row.unit);
    badge(row.quality, format(channel?.quality), classes[channel?.quality]);
    row.age.textContent = format(channel?.age_ms, "ms");
  });
  renderArchitecture(data);
}

function dropHold(reason) {
  if (hold && reason) feedback("Ngừng giữ lệnh: " + reason, "error");
  hold = null;
}

async function keepHold() {
  if (!hold || holdSending || busy || !online || performance.now() < hold.next) return;
  if (!lease || lease.token !== hold.token) { dropHold("lease đã đổi hoặc hết hạn."); return; }
  holdSending = true;
  try {
    const data = await api("set", {source: hold.source, lease: hold.token, power_w: hold.power, ttl: hold.ttl});
    if (!hold) return;
    if (data.ok) { hold.next = performance.now() + hold.ttl * 400; hold.count++; }
    else dropHold(translateError(data.error));
  } catch {
    if (hold) hold.next = performance.now() + 500;
  } finally { holdSending = false; }
}

function paintLease() {
  if (lease && lease.expires <= performance.now()) lease = null;
  if (hold && (!lease || lease.token !== hold.token)) dropHold(lease ? "lease đã đổi." : "lease đã hết hạn.");
  write("hold-state", hold ? `Đang giữ ${hold.power} W · tự gửi lại mỗi ${(hold.ttl * .4).toFixed(1)} s · đã gửi ${hold.count} lần`
    : "Chưa giữ lệnh nào.");
  write("grant-button", lease ? "Gia hạn lease" : "Cấp lease");
  write("lease-owner", lease ? "Lease " + lease.source + " của tab này"
    : leaseSource ? "Core báo lease " + leaseSource : "Chưa có lease");
  write("lease-token", lease?.token ?? dash);
  write("lease-clock", lease ? Math.ceil(Math.max(0, lease.expires - performance.now()) / 1000) + " s" : dash);
}

function can(role) { return me !== null && roles[me.role] >= roles[role]; }

function refreshControls() {
  const operate = busy || !online || !can("operator");
  controls.forEach(control => { control.disabled = operate; });
  ["schedule-add", "schedule-reload", "schedule-apply"].forEach(id => { $(id).disabled = operate; });
}

function showLogin(message) {
  me = null;
  dropHold();
  lease = null;
  $("workspace").hidden = true;
  $("userbar").hidden = true;
  $("login").hidden = false;
  write("login-error", message ?? "");
}

function setUser(user) {
  me = {user: user.user, role: user.role};
  $("login").hidden = true;
  $("workspace").hidden = false;
  $("userbar").hidden = false;
  write("user-name", me.user);
  write("user-role", me.role);
  $("admin-users").hidden = !can("admin");
  refreshControls();
  void loadConfig();
  if (can("admin")) void loadUsers();
}

function disconnected(coreDown) {
  const nextState = coreDown ? "core-offline" : "web-offline";
  if ($("connection").dataset.state === nextState) return;
  online = false;
  dropHold();
  lease = null;
  leaseSource = null;
  $("offline").hidden = false;
  write("offline-title", coreDown ? "MẤT KẾT NỐI CORE" : "MẤT KẾT NỐI WEB");
  write("offline-detail", coreDown ? "Guard L2 / DO3 giữ STOP." : "Kiểm tra mạng LAN.");
  write("connection", coreDown ? "Core mất kết nối" : "Web mất kết nối");
  $("connection").dataset.state = nextState;
  render({});
  paintLease();
  refreshControls();
}

let feedbackTimer = 0;
function feedback(message, tone) {
  if (me === null) write("login-error", message);  // e.g. STOP pressed on the login screen
  const element = $("feedback");
  clearTimeout(feedbackTimer);
  feedbackTimer = setTimeout(() => { element.hidden = true; }, tone === "error" ? 9000 : 4000);
  element.hidden = false;
  element.dataset.tone = tone;
  element.textContent = message;
}

async function api(path, payload) {
  const options = {cache: "no-store", signal: AbortSignal.timeout(payload === undefined ? 1200 : 4800)};
  if (payload !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(payload);
  }
  const response = await fetch("/api/" + path, options);
  const data = await response.json();
  if (response.status === 401 && path !== "login" && me !== null) showLogin("Phiên đăng nhập đã hết hạn.");
  return data;
}

async function poll() {
  if (polling || me === null) return;
  polling = true;
  const version = mutationVersion;
  try {
    const data = await api("status");
    if (version !== mutationVersion) return;
    if (!data.ok) {
      if (data.code === "login_required") return;
      if (data.code !== "web_busy") disconnected(data.code === "core_unavailable");
      return;
    }
    online = true;
    $("offline").hidden = true;
    write("connection", "Core đã kết nối");
    $("connection").dataset.state = "online";
    write("updated", "Cập nhật " + clock.format(new Date()));
    if (firstStatus) {
      modeForm.elements.namedItem("mode").value = data.mode;
      if (data.mode === "LOCAL" || data.mode === "REMOTE") grantForm.elements.namedItem("source").value = data.mode;
      firstStatus = false;
    }
    leaseSource = data.lease_source ?? null;
    if (lease && lease.source !== leaseSource) lease = null;
    paintLease();
    render(data);
    refreshControls();
    if (!scheduleLoaded) void pollEvents();
  } catch {
    if (version === mutationVersion) disconnected(false);
  } finally {
    polling = false;
  }
}

const messages = {
  stop: "Core đã nhận STOP. Theo dõi đối chiếu trạng thái PCS.",
  mode: "Đã đổi chế độ. Chờ PCS đối chiếu trạng thái.",
  grant: "Core đã cấp/gia hạn lease cho tab này.",
  revoke: "Đã yêu cầu thu hồi lease.",
  reset: "Đã reset FAULT.",
  enable: "Core đã nhận Enable. Theo dõi Guard Armed và PCS Started.",
  set: "Core đã nhận SET_P. Theo dõi kết quả đọc lại từ PCS.",
  schedule: "Đã áp dụng lịch AUTO (lịch tạm, mất khi restart Core).",
};

const errorMap = {
  "source forbidden in current mode": "Chế độ vận hành hiện tại không cho phép cấp lease cho nguồn này (chỉ cấp LOCAL khi ở LOCAL, REMOTE khi ở REMOTE).",
  "clear FAULT, choose operating mode and check guard": "Cần Reset FAULT, chọn chế độ vận hành (khác MAINTENANCE) và kiểm tra Guard trước khi Enable.",
  "active lease required": "Cần có lease còn hiệu lực cho chế độ hiện tại trước khi Enable.",
  "command locked, invalid, or lease denied": "Lệnh SET_P bị từ chối (hệ thống đang khóa, chưa Enable, hoặc lease không hợp lệ/đã hết hạn).",
  "invalid lease source": "Nguồn lease không hợp lệ (chỉ nhận LOCAL hoặc REMOTE).",
  "integer power, local/remote source and lease required": "Cần công suất là số nguyên (W), nguồn LOCAL/REMOTE và mã lease hợp lệ.",
  "authority changed during enable": "Quyền điều khiển vừa thay đổi trong lúc Enable, vui lòng thử lại.",
  "unknown action": "Thao tác không được hỗ trợ.",
  "storage failed": "Lỗi ghi bộ nhớ lưu trữ (storage) trên Pi 4.",
  "schedule change requires a stopped, non-enabled system": "Chỉ đổi lịch khi hệ thống chưa Enable. Bấm STOP hoặc đổi chế độ trước.",
  "schedule windows must be nonoverlapping and within one day": "Các khung giờ không được chồng nhau, giờ kết thúc phải sau giờ bắt đầu.",
  "schedule must contain at most 24 windows": "Lịch tối đa 24 khung giờ.",
  "invalid schedule window": "Khung giờ không hợp lệ.",
  "schedule power must be an integer": "Công suất của khung phải là số nguyên (W).",
  "login required": "Cần đăng nhập.",
  "lease to renew is no longer valid": "Lease của tab này không còn hiệu lực (hết hạn hoặc nguồn khác đã nhận). Bấm Cấp lease lần nữa để nhận lease mới (PCS sẽ dừng khi chuyển quyền).",
  "role operator or higher required": "Cần vai trò operator trở lên.",
  "role engineer or higher required": "Cần vai trò engineer trở lên.",
  "role admin or higher required": "Cần vai trò admin.",
  "invalid user or password": "Sai tài khoản hoặc mật khẩu.",
  "too many failed logins, wait a minute": "Sai quá 5 lần, chờ 1 phút rồi thử lại.",
  "four-eyes rule: the author cannot approve or reject their own draft": "Luật 4 mắt: tác giả không tự duyệt/từ chối nháp của mình.",
  "protection lock: safety.yaml changes need an admin approval": "Khóa bảo vệ: nháp đổi safety.yaml phải do admin duyệt.",
  "apply only while the PCS is stopped and not enabled": "Chỉ áp dụng khi PCS đã dừng và chưa Enable.",
  "config apply pending: Core restarts with the new version": "Đang áp dụng cấu hình: chờ Core khởi động lại.",
  "draft does not change anything": "Nháp không thay đổi gì so với bản đang chạy.",
  "only a version that has run before can be restored": "Chỉ quay về được bản đã từng chạy.",
  "an update request is already in progress": "Đang có một lần cập nhật chưa xong.",
  "update only while the PCS is stopped and not enabled (STOP, MAINTENANCE)": "Chỉ cập nhật khi PCS đã dừng và chưa Enable: bấm STOP rồi chọn MAINTENANCE.",
  "no other slot to roll back to": "Slot kia chưa có bản nào để quay về.",
};

function translateError(message) {
  if (!message) return "Core từ chối thao tác.";
  if (errorMap[message]) return errorMap[message];
  if (message.startsWith("safe stop not established: ")) {
    const detail = message.slice("safe stop not established: ".length);
    return "Hệ thống chưa ở trạng thái dừng an toàn: " +
      (detail === "check PCS and storage" ? "kiểm tra lại PCS và bộ nhớ lưu trữ (storage)." : detail + ".");
  }
  const rangeMatch = /^(\w+) must be in \[([^,]+), ([^\]]+)\]$/.exec(message);
  if (rangeMatch) {
    const labels = {seconds: "Thời hạn lease", power_w: "Công suất", ttl: "TTL",
      start_minute: "Giờ bắt đầu (phút)", end_minute: "Giờ kết thúc (phút)"};
    const label = labels[rangeMatch[1]] ?? rangeMatch[1];
    return `${label} phải nằm trong khoảng [${rangeMatch[2]}, ${rangeMatch[3]}].`;
  }
  return message;
}

async function submit(action, payload = {}) {
  const isStop = action === "stop";
  if (!isStop && busy) return;
  if (isStop) {
    dropHold();
    ++stopGeneration;
    $("stop").disabled = true;
  }
  else busy = true;
  const stopAtSubmit = stopGeneration;
  ++mutationVersion;
  refreshControls();
  const start = performance.now();
  try {
    const data = await api(action, payload);
    if (stopAtSubmit !== stopGeneration) return;
    if (!data.ok) {
      if (data.code === "core_unavailable") {
        disconnected(true);
        feedback("Chưa xác nhận thao tác · " + data.error, "error");
      } else {
        if (action === "grant") { lease = null; paintLease(); }  // stale token: next click takes a new lease
        feedback(translateError(data.error), "error");
      }
      return;
    }
    if (action === "grant") {
      if (!data.renewed) dropHold();
      leaseSource = payload.source;
      const estimatedExpiry = performance.now() + data.remaining_s * 1000 - (performance.now() - start);
      lease = {source: payload.source, token: data.lease, expires: estimatedExpiry};
    } else if (action === "set") {
      hold = setForm.elements.namedItem("hold").checked
        ? {...payload, power: payload.power_w, token: payload.lease, next: performance.now() + payload.ttl * 400, count: 0}
        : null;
    } else if (action === "mode" || action === "revoke" || action === "stop") {
      dropHold();
      lease = action === "stop" ? lease : null;
      if (action !== "stop") leaseSource = null;
    }
    paintLease();
    if (action === "schedule") markSchedule(false);
    feedback(messages[action], "success");
  } catch {
    if (stopAtSubmit === stopGeneration) {
      feedback("Chưa xác nhận thao tác. Kiểm tra kết nối và trạng thái Core.", "error");
    }
  } finally {
    if (isStop) $("stop").disabled = false;
    else busy = false;
    ++mutationVersion;
    refreshControls();
    void poll();
  }
}

modeForm.addEventListener("submit", event => {
  event.preventDefault();
  void submit("mode", {mode: modeForm.elements.namedItem("mode").value});
});
grantForm.addEventListener("submit", event => {
  event.preventDefault();
  const source = grantForm.elements.namedItem("source").value;
  void submit("grant", {source, seconds: grantForm.elements.namedItem("seconds").valueAsNumber,
    lease: lease && lease.source === source ? lease.token : null});
});
setForm.addEventListener("submit", event => {
  event.preventDefault();
  paintLease();
  if (!lease) {
    feedback("Cấp lease LOCAL hoặc REMOTE trong tab này trước khi gửi SET_P.", "error");
    return;
  }
  void submit("set", {source: lease.source, lease: lease.token,
    power_w: setForm.elements.namedItem("power_w").valueAsNumber,
    ttl: setForm.elements.namedItem("ttl").valueAsNumber});
});
// Bỏ tích "Giữ" = thôi gửi lại: PCS dừng khi lệnh đang chạy hết TTL (dead-man).
setForm.elements.namedItem("hold").addEventListener("change", event => {
  if (!event.target.checked && hold) {
    const ttl = hold.ttl;
    dropHold();
    feedback(`Đã bỏ Giữ: PCS sẽ dừng sau tối đa ${ttl} s (hết TTL).`, "success");
    refreshControls();
  }
});
$("presets").addEventListener("click", event => {
  const button = event.target.closest("button[data-power]");
  if (!button) return;
  setForm.elements.namedItem("power_w").value = button.dataset.power;
  setForm.requestSubmit();
});
["stop", "revoke", "reset", "enable"].forEach(action => {
  $(action).addEventListener("click", () => { void submit(action); });
});

// -- M2: login, configver, accounts ------------------------------------------------------------
const statusText = {draft: "Nháp", approved: "Đã duyệt", rejected: "Từ chối", applied: "Đang chạy",
  superseded: "Đã thay"};

async function configAction(action, payload, message) {
  try {
    const data = await api(action, payload);
    if (!data.ok) { feedback(translateError(data.error), "error"); return null; }
    if (message) feedback(message, "success");
    return data;
  } catch {
    feedback("Chưa xác nhận thao tác. Kiểm tra kết nối.", "error");
    return null;
  }
}

async function loadConfig() {
  if (me === null) return;
  let data;
  try { data = await api("config_list", {}); } catch { return; }
  if (!data.ok) return;
  badge($("config-summary"), data.managed ? `Đang chạy v${data.applied}` : "Chưa quản lý",
    data.apply_pending ? "warn" : data.managed ? "good" : "bad");
  if (data.apply_pending) write("config-summary", `Đang áp dụng v${data.apply_pending}`);
  const body = $("config-body");
  body.replaceChildren(...data.versions.map(item => {
    const row = document.createElement("tr");
    row.dataset.version = item.version;
    row.setAttribute("aria-selected", String(item.version === selectedVersion));
    [`v${item.version}`, statusText[item.status] ?? item.status, item.author, item.approver ?? dash, item.note,
     item.safety ? "Có" : ""].forEach(text => row.append(node("td", text)));
    return row;
  }));
}

async function showVersion(version) {
  selectedVersion = version;
  const data = await configAction("config_show", {version});
  if (!data) return;
  $("config-detail").hidden = false;
  write("config-detail-title", `v${data.version} · ${statusText[data.status] ?? data.status} · ${data.author}`);
  $("config-changes").replaceChildren(...data.changes.map(change => {
    const row = document.createElement("tr");
    change.forEach(value => row.append(node("td", typeof value === "string" ? value : JSON.stringify(value) ?? dash)));
    return row;
  }));
  write("config-detail-note", `Ghi chú: ${data.note}` + (data.reason ? ` · Lý do: ${data.reason}` : "") +
    (data.safety_changed ? " · Đổi safety.yaml: cần admin duyệt" : ""));
  const engineer = can("engineer");
  const mine = data.author === me.user;
  $("config-approve").disabled = !engineer || mine || data.status !== "draft" || (data.safety_changed && !can("admin"));
  $("config-reject").disabled = !engineer || mine || data.status !== "draft";
  $("config-apply").disabled = !engineer || data.status !== "approved";
  $("config-rollback").disabled = !engineer || data.status !== "superseded";
  void loadConfig();
}

function parseChanges(text) {
  return text.split("\n").map(line => line.trim()).filter(Boolean).map(line => {
    const match = /^(site|safety)\s+([\w.]+)\s+(.+)$/.exec(line);
    if (!match) throw new Error(`Dòng không hợp lệ: ${line}`);
    let value;
    try { value = JSON.parse(match[3]); } catch { value = match[3]; }
    return [match[1], match[2], value];
  });
}

async function loadUsers() {
  const data = await configAction("users", {});
  if (!data) return;
  $("users-body").replaceChildren(...data.users.map(user => {
    const row = document.createElement("tr");
    row.append(node("td", user.user), node("td", user.role), node("td", user.disabled ? "Đã khóa" : "Hoạt động"));
    const cell = document.createElement("td");
    if (!user.disabled && user.user !== me.user) {
      const button = node("button", "Khóa", "button secondary");
      button.type = "button";
      button.addEventListener("click", async () => {
        if (await configAction("user_disable", {user: user.user}, `Đã khóa ${user.user}.`)) void loadUsers();
      });
      cell.append(button);
    }
    row.append(cell);
    return row;
  }));
}

$("login-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.target;
  write("login-error", "Đang kiểm tra…");
  try {
    const data = await api("login", {user: form.elements.namedItem("user").value,
      password: form.elements.namedItem("password").value});
    form.elements.namedItem("password").value = "";
    if (!data.ok) { write("login-error", translateError(data.error)); return; }
    firstStatus = true;
    setUser(data);
    void poll();
  } catch { write("login-error", "Không kết nối được Web."); }
});
$("logout").addEventListener("click", async () => {
  try { await api("logout", {}); } catch { /* cookie expires anyway */ }
  showLogin("Đã đăng xuất.");
});
$("config-body").addEventListener("click", event => {
  const row = event.target.closest("tr[data-version]");
  if (row) void showVersion(Number(row.dataset.version));
});
$("config-approve").addEventListener("click", async () => {
  if (await configAction("config_approve", {version: selectedVersion}, `Đã duyệt v${selectedVersion}.`)) void showVersion(selectedVersion);
});
$("config-reject").addEventListener("click", async () => {
  const reason = $("config-reason").value;
  if (await configAction("config_reject", {version: selectedVersion, reason}, `Đã từ chối v${selectedVersion}.`)) void showVersion(selectedVersion);
});
$("config-apply").addEventListener("click", async () => {
  if (!confirm(`Áp dụng v${selectedVersion}? Core sẽ khởi động lại vào MAINTENANCE.`)) return;
  if (await configAction("config_apply", {version: selectedVersion},
    `Đã yêu cầu áp dụng v${selectedVersion}. Core khởi động lại, trang sẽ tự kết nối lại.`)) void loadConfig();
});
$("config-rollback").addEventListener("click", async () => {
  const data = await configAction("config_rollback", {version: selectedVersion, note: `rollback to v${selectedVersion}`});
  if (data) { feedback(`Đã tạo nháp v${data.version} quay về v${selectedVersion}; cần người khác duyệt.`, "success"); void showVersion(data.version); }
});
$("draft-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.target;
  let changes;
  try { changes = parseChanges(form.elements.namedItem("changes").value); }
  catch (error) { feedback(error.message, "error"); return; }
  const data = await configAction("config_draft", {changes, note: form.elements.namedItem("note").value});
  if (data) {
    feedback(`Đã tạo nháp v${data.version} (${data.changes.length} thay đổi); cần người khác duyệt.`, "success");
    form.reset();
    void showVersion(data.version);
  }
});
$("password-form").addEventListener("submit", async event => {
  event.preventDefault();
  const field = event.target.elements.namedItem("password");
  if (await configAction("user_password", {user: me.user, password: field.value}, "Đã đổi mật khẩu. Đăng nhập lại.")) {
    showLogin("Đã đổi mật khẩu. Đăng nhập lại.");
  }
  field.value = "";
});
$("user-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.target;
  const payload = {user: form.elements.namedItem("user").value, role: form.elements.namedItem("role").value,
    password: form.elements.namedItem("password").value};
  if (await configAction("user_add", payload, `Đã thêm ${payload.user}.`)) { form.reset(); void loadUsers(); }
});

// -- Tab Cập nhật (M6 qua Web): Web lưu gói, Core kiểm quyền admin + PCS dừng, dịch vụ root cài A/B --------------
const updateEvents = {installed: "Cài thành công", rolled_back: "Lỗi → tự quay về", manual_rollback: "Quay về tay"};
let updateBusy = false;
async function loadUpdate() {
  if (me === null || $("update-summary").closest("section").hidden) return;
  let data;
  try { data = await api("update_status"); } catch { return; }
  if (!data.ok) return;
  for (const slot of ["a", "b"]) {
    const box = $("slot-" + slot), active = data.active === slot;
    box.classList.toggle("active", active);
    box.querySelector("strong").textContent = data.slots[slot] ?? "trống";
    box.querySelector("small").textContent = active ? "đang chạy" : data.slots[slot] ? "dự phòng (quay về được)" : "";
  }
  const pending = data.pending, result = data.result;
  badge($("update-summary"), pending ? "Đang " + (pending.action === "rollback" ? "quay về" : "cài") + "…"
    : data.active ? `Đang chạy ${data.slots[data.active]}` : "Chưa có slot", pending ? "warn" : "good");
  let state = pending ? "Dịch vụ đang khởi động lại, trang sẽ tự kết nối lại (khoảng 1 phút)." : "";
  if (!pending && result) {
    state = (result.ok ? "✔ " : "✘ ") + (result.action === "rollback" ? "Quay về: " : "Cài đặt: ") + result.message;
  }
  if (!pending && !data.idle) state = (state ? state + " · " : "") + "PCS đang chạy hoặc đã Enable: STOP và chọn MAINTENANCE trước khi cập nhật.";
  write("update-state", state);
  const admin = can("admin");
  $("update-admin").hidden = !admin;
  $("update-viewonly").hidden = admin;
  const blocked = !admin || Boolean(pending) || !data.idle || updateBusy;
  $("update-install").disabled = blocked;
  $("update-rollback").disabled = blocked || !data.slots[data.active === "a" ? "b" : "a"];
  $("update-history").replaceChildren(...data.history.slice().reverse().map(item => {
    const row = document.createElement("tr");
    [new Date(item.utc * 1000).toLocaleString("vi-VN"), updateEvents[item.event] ?? item.event, item.version ?? dash,
     item.slot ?? dash, item.error ?? (item.key_id ? "khóa " + item.key_id : "")].forEach(t => row.append(node("td", t)));
    return row;
  }));
  write("update-keys", data.trusted_keys.length ? "Khóa ký tin cậy: " + data.trusted_keys.join(", ")
    : "Chưa có khóa ký tin cậy: gói sẽ bị từ chối (cài khóa bằng zoe_ems.update trust).");
}
$("update-form").addEventListener("submit", async event => {
  event.preventDefault();
  const file = $("update-file").files[0];
  if (!file) return;
  if (!confirm(`Cài ${file.name}? PCS phải đang dừng. Các dịch vụ sẽ khởi động lại khoảng 1 phút.`)) return;
  updateBusy = true;
  $("update-install").disabled = true;
  feedback(`Đang tải lên ${(file.size / 1048576).toFixed(1)} MB…`, "success");
  try {
    const response = await fetch("/api/update_upload", {method: "POST", body: file, cache: "no-store",
      headers: {"Content-Type": "application/octet-stream"}});
    const data = await response.json();
    if (data.ok) { feedback("Đã gửi yêu cầu cài. Dịch vụ sẽ khởi động lại, trang tự kết nối lại.", "success"); $("update-form").reset(); }
    else feedback(translateError(data.error), "error");
  } catch { feedback("Tải lên lỗi hoặc mất kết nối.", "error"); }
  finally { updateBusy = false; void loadUpdate(); }
});
$("update-rollback").addEventListener("click", async () => {
  if (!confirm("Quay về phiên bản ở slot kia? Các dịch vụ sẽ khởi động lại.")) return;
  if (await configAction("update_rollback", {}, "Đã gửi yêu cầu quay về. Trang sẽ tự kết nối lại.")) void loadUpdate();
});

function showTab(tab) {
  if (!document.querySelector(`#tabs button[data-tab="${tab}"]`)) return;
  document.querySelectorAll("#tabs button").forEach(b => b.setAttribute("aria-selected", String(b.dataset.tab === tab)));
  document.querySelectorAll("section.tab").forEach(section => { section.hidden = section.dataset.tab !== tab; });
  if (tab === "log" || tab === "schedule") void pollEvents();
  if (tab === "update") void loadUpdate();
  history.replaceState(null, "", tab === "overview" ? location.pathname : "#" + tab);
}
$("tabs").addEventListener("click", event => {
  const tab = event.target.closest("button[data-tab]")?.dataset.tab;
  if (tab) showTab(tab);
});

async function start() {
  try {
    const data = await api("whoami");
    if (data.ok) { setUser(data); void poll(); if (location.hash) showTab(location.hash.slice(1)); return; }
    showLogin(data.code === "core_unavailable" ? "Core chưa kết nối; thử lại sau." : "");
  } catch { showLogin("Không kết nối được Web."); }
}

refreshControls();
void start();
setInterval(poll, intervalMs);
setInterval(() => { if (me !== null) void loadConfig(); }, 5000);
setInterval(paintLease, 200);
setInterval(() => { void loadUpdate(); }, 3000);
setInterval(() => { void keepHold(); }, 250);
setInterval(() => { if (me !== null) void pollEvents(); }, 3000);
