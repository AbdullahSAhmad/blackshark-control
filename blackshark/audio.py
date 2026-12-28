"""PipeWire / EasyEffects side: card profile, volumes and the mic processing chain."""

import glob
import json
import os
import re
import shutil
import subprocess
import time

CARD_MATCH = "BlackShark_V2_Pro"
USB_ID = "1532:0555"
EE_SOURCE = "easyeffects_source"
EE_INPUT_DIR = os.path.expanduser("~/.config/easyeffects/input")

MIC_PRESETS = {
    "off": "Mic processing off",
    "BlackShark Clear Mic": "AI noise removal + broadcast voice",
    "BlackShark Natural Mic": "Light cleanup, no noise removal",
}


def _run(*args, check=False):
    try:
        r = subprocess.run(args, capture_output=True, text=True)
    except FileNotFoundError:
        if check:
            raise RuntimeError(f"{args[0]} is not installed")
        return ""
    if check and r.returncode:
        raise RuntimeError(r.stderr.strip() or f"{args[0]} failed")
    return r.stdout


def _pactl_list(kind):
    """Parse `pactl list short <kind>` into (index, name) tuples."""
    out = []
    for line in _run("pactl", "list", "short", kind).splitlines():
        cols = line.split("\t")
        if len(cols) >= 2:
            out.append((cols[0], cols[1]))
    return out


def card_name():
    for _, name in _pactl_list("cards"):
        if CARD_MATCH in name:
            return name
    return None


def sink_name():
    for _, name in _pactl_list("sinks"):
        if CARD_MATCH in name:
            return name
    return None


def source_name():
    for _, name in _pactl_list("sources"):
        if CARD_MATCH in name and not name.endswith(".monitor"):
            return name
    return None


def active_profile():
    card = card_name()
    if not card:
        return None
    block = _run("pactl", "list", "cards").split("Name: " + card, 1)
    if len(block) < 2:
        return None
    m = re.search(r"Active Profile: (\S+)", block[1])
    return m.group(1) if m else None


def profiles():
    """[(name, description)] of the headset card's available profiles."""
    card = card_name()
    if not card:
        return []
    block = _run("pactl", "list", "cards").split("Name: " + card, 1)
    if len(block) < 2:
        return []
    block = block[1].split("\nCard #", 1)[0]
    section = block.split("Profiles:", 1)[-1].split("Active Profile:", 1)[0]
    out = []
    for m in re.finditer(r"^\s+(\S+): (.+?) \(sinks: (\d+), sources: (\d+).*available: (\w+)\)",
                         section, re.M):
        name, desc, sinks, sources, avail = m.groups()
        if avail == "yes" and name != "off":
            out.append((name, desc))
    return out


def set_profile(name):
    card = card_name()
    if card:
        _run("pactl", "set-card-profile", card, name)
        # The headset's mic gets a new node name after a profile switch.
        for _ in range(20):
            time.sleep(0.1)
            if source_name():
                break
        sync_easyeffects_input()


def use_best_profile():
    """Analog stereo output + mic: the USB stream is identical, but the
    IEC958 (digital) profile is meant for S/PDIF and confuses some apps."""
    card = card_name()
    if card:
        set_profile("output:analog-stereo+input:mono-fallback")


def _volume_pct(kind, name):
    out = _run("pactl", f"get-{kind}-volume", name)
    m = re.search(r"(\d+)%", out)
    return int(m.group(1)) if m else None


def mic_volume():
    src = source_name()
    return _volume_pct("source", src) if src else None


def set_mic_volume(pct):
    src = source_name()
    if src:
        _run("pactl", "set-source-volume", src, f"{int(pct)}%")


def output_volume():
    sink = sink_name()
    return _volume_pct("sink", sink) if sink else None


def set_output_volume(pct):
    sink = sink_name()
    if sink:
        _run("pactl", "set-sink-volume", sink, f"{int(pct)}%")


# The dongle also has a hardware volume, which it remembers between computers.
# We scale volume in software, so a low level left by another one (Synapse on
# Windows, say) would cap the loudness here. Not 100%: firmware 2.6 is reported
# to reach full loudness far below this, and to stop sending Volume Up at 100%.
HW_VOLUME = 70


def _alsa_card():
    for path in glob.glob("/proc/asound/card*/usbid"):
        try:
            with open(path) as f:
                if f.read().strip() == USB_ID:
                    return re.search(r"card(\d+)", path).group(1)
        except OSError:
            continue
    return None


def reset_hardware_volume():
    """Undo a hardware level stored in the dongle. True if it was changed."""
    card, sink = _alsa_card(), sink_name()
    if card is None or not sink:
        return False
    block = _run("pactl", "list", "sinks").split("Name: " + sink, 1)
    flags = re.search(r"Flags: (.*)", block[1]) if len(block) == 2 else None
    if not flags or "HW_VOLUME_CTRL" in flags.group(1):
        return False  # without the software-volume rule, this is the system volume
    level = re.search(r"\[(\d+)%\]", _run("amixer", "-c", card, "sget", "PCM"))
    if not level or abs(int(level.group(1)) - HW_VOLUME) <= 1:
        return False
    _run("amixer", "-q", "-c", card, "sset", "PCM", f"{HW_VOLUME}%")
    return True


def make_default():
    """Route system audio to the headset."""
    sink = sink_name()
    if sink:
        _run("pactl", "set-default-sink", sink)


# -- activity (for auto power-off) -------------------------------------------

def _pw_objects():
    """PipeWire's object graph as {id: object}, or None if it can't be read."""
    text = _run("pw-dump")
    decoder, pos, objects = json.JSONDecoder(), 0, {}
    try:
        # If something changes mid-dump, pw-dump appends further JSON arrays.
        while text[pos:].strip():
            pos += len(text[pos:]) - len(text[pos:].lstrip())
            batch, pos = decoder.raw_decode(text, pos)
            for o in batch:
                if o.get("info"):
                    objects[o["id"]] = o
                else:
                    objects.pop(o["id"], None)
    except ValueError:
        return None
    return objects or None


def _is_type(obj, kind):
    return obj.get("type", "").endswith(":" + kind)


def headset_usage(objects=None):
    """(in_use, meter_links): is anything really playing to or recording from
    the headset, directly or through EasyEffects?

    Level meters (the Sound settings window, pavucontrol) don't count as use,
    but they hold the mic open, which stops the headset powering itself off.
    Their links are returned so they can be detached. None if unknown."""
    objects = objects or _pw_objects()
    if objects is None:
        return None
    nodes = {i: o["info"].get("props", {}) for i, o in objects.items() if _is_type(o, "Node")}
    links = [o["info"] for o in objects.values() if _is_type(o, "Link")]
    headset = [i for i, p in nodes.items() if CARD_MATCH in str(p.get("node.name"))]

    def streams(here, there):
        """Links to app streams reachable from the headset in one direction."""
        found, todo, seen = [], list(headset), set(headset)
        while todo:
            node = todo.pop()
            for ln in links:
                other = ln[there]
                if ln[here] != node or other not in nodes:
                    continue
                if str(nodes[other].get("media.class")).startswith("Stream/"):
                    found.append((other, ln))
                elif other not in seen:
                    seen.add(other)
                    todo.append(other)
        return found

    in_use, meters = False, []
    for node, ln in (streams("output-node-id", "input-node-id")
                     + streams("input-node-id", "output-node-id")):
        if str(nodes[node].get("resample.peaks")).lower() == "true":
            meters.append({"out": ln["output-port-id"], "in": ln["input-port-id"],
                           "serials": _port_serials(objects, ln)})
        elif objects[node]["info"].get("state") == "running":
            in_use = True
    return in_use, meters


def _port_serials(objects, link):
    # Ids get reused, serials don't: they tell whether a port is still the same one.
    return [objects.get(link[k], {}).get("info", {}).get("props", {}).get("object.serial")
            for k in ("output-port-id", "input-port-id")]


def detach_meters(meters):
    for m in meters:
        _run("pw-link", "-d", str(m["out"]), str(m["in"]))


def reattach_meters(meters):
    objects = _pw_objects() or {}
    for m in meters:
        now = _port_serials(objects, {"output-port-id": m["out"], "input-port-id": m["in"]})
        if None not in now and now == m["serials"]:
            _run("pw-link", str(m["out"]), str(m["in"]))


# -- EasyEffects mic chain ---------------------------------------------------

def easyeffects_available():
    return shutil.which("easyeffects") is not None


def easyeffects_running():
    return EE_SOURCE in (n for _, n in _pactl_list("sources"))


def _wait_for_easyeffects(seconds):
    for _ in range(int(seconds * 10)):
        if easyeffects_running():
            return True
        time.sleep(0.1)
    return False


def start_easyeffects():
    if not easyeffects_available():
        raise RuntimeError("EasyEffects is not installed")
    already = subprocess.run(["pgrep", "-x", "easyeffects"], capture_output=True).returncode == 0
    if already:
        # It may still be starting up, or be left over from a PipeWire restart
        # (running, but without its virtual devices). Only replace it in the
        # second case: a new launch would just hand off to the stale instance.
        if _wait_for_easyeffects(5):
            return
        subprocess.run(["pkill", "-x", "easyeffects"])
        time.sleep(1)
    subprocess.Popen(["easyeffects", "--gapplication-service"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    _wait_for_easyeffects(5)


def sync_easyeffects_input(force=False):
    """Point EasyEffects' mic chain at the headset mic's current node name.

    The node is renamed whenever the card profile changes or the dongle is
    replugged, which otherwise leaves the processed mic silent."""
    src = source_name()
    # Leave EasyEffects alone unless our mic chain is in use: it may be
    # processing some other microphone.
    if not src or (not force and current_mic_preset() == "off"):
        return
    base = "com.github.wwmm.easyeffects.streaminputs"
    if _run("gsettings", "get", base, "input-device").strip().strip("'") != src:
        _run("gsettings", "set", base, "use-default-input-device", "false")
        _run("gsettings", "set", base, "input-device", src)


def _compressor(threshold, ratio, makeup):
    return {
        "bypass": False, "mode": "Downward", "attack": 5.0, "release": 120.0,
        "threshold": threshold, "ratio": ratio, "knee": -6.0, "makeup": makeup,
        "input-gain": 0.0, "output-gain": 0.0, "dry": -80.01, "wet": 0.0,
        "hpf-mode": "off", "lpf-mode": "off",
        "sidechain": {"type": "Feed-forward", "mode": "RMS", "source": "Middle",
                      "stereo-split-source": "Left/Right", "preamp": 0.0,
                      "reactivity": 10.0, "lookahead": 0.0},
    }


def _preset_json(name):
    hpf = {"bypass": False, "type": "High-pass", "mode": "RLC (BT)", "slope": "x2",
           "frequency": 90.0, "input-gain": 0.0, "output-gain": 0.0}
    limiter = {"bypass": False, "mode": "Herm Thin", "threshold": -1.5,
               "lookahead": 5.0, "attack": 5.0, "release": 20.0,
               "input-gain": 0.0, "output-gain": 0.0, "gain-boost": True}
    # The headset mic is mono and EasyEffects feeds it to the left channel
    # only; copy it to both so stereo recorders aren't one-sided.
    mono = {"bypass": False, "mode": "LR > LL (Mono Left Channel)",
            "input-gain": 0.0, "output-gain": 0.0}
    if name == "BlackShark Clear Mic":
        chain = {
            "stereo_tools#0": mono,
            "filter#0": hpf,
            "rnnoise#0": {"bypass": False, "model-path": "", "enable-vad": True,
                          "vad-thres": 60.0, "release": 30.0, "wet": 0.0,
                          "input-gain": 0.0, "output-gain": 0.0},
            "deesser#0": {"bypass": False, "detection": "RMS", "mode": "Wide",
                          "threshold": -24.0, "ratio": 3.0, "makeup": 0.0,
                          "f1-freq": 6000.0, "f2-freq": 4500.0, "f2-level": 12.0,
                          "input-gain": 0.0, "output-gain": 0.0},
            "compressor#0": _compressor(-22.0, 3.5, 5.0),
            "limiter#0": limiter,
        }
    else:
        chain = {
            "stereo_tools#0": mono,
            "filter#0": hpf,
            "compressor#0": _compressor(-18.0, 2.0, 2.0),
            "limiter#0": limiter,
        }
    return {"input": {"blocklist": [], "plugins_order": list(chain), **chain}}


def install_mic_presets():
    os.makedirs(EE_INPUT_DIR, exist_ok=True)
    for name in MIC_PRESETS:
        if name == "off":
            continue
        with open(os.path.join(EE_INPUT_DIR, name + ".json"), "w") as f:
            json.dump(_preset_json(name), f, indent=4)


def _empty_preset():
    path = os.path.join(EE_INPUT_DIR, "BlackShark Off.json")
    with open(path, "w") as f:
        json.dump({"input": {"blocklist": [], "plugins_order": []}}, f, indent=4)
    return "BlackShark Off"


def apply_mic_preset(name):
    """Load a mic preset into EasyEffects and make the processed mic the
    system default input, or restore the raw headset mic for "off"."""
    if name == "off":
        src = source_name()
        if src:
            _run("pactl", "set-default-source", src)
        if easyeffects_running():
            _run("easyeffects", "-l", _empty_preset())
        return
    install_mic_presets()
    if not easyeffects_running():
        start_easyeffects()
    sync_easyeffects_input(force=True)
    _run("easyeffects", "-l", name, check=True)
    _run("pactl", "set-default-source", EE_SOURCE)


def current_mic_preset():
    out = _run("gsettings", "get", "com.github.wwmm.easyeffects", "last-used-input-preset").strip().strip("'")
    default = _run("pactl", "get-default-source").strip()
    if out in MIC_PRESETS and default == EE_SOURCE:
        return out
    return "off"
