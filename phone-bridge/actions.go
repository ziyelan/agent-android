package main

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	reCoord = regexp.MustCompile(`^(\d+)\s*,\s*(\d+)$`)
	reRef   = regexp.MustCompile(`^@?(e\d+)$`)
)

var keyMap = map[string]string{
	"home":        "3",
	"back":        "4",
	"call":        "5",
	"endcall":     "6",
	"up":          "19",
	"down":        "20",
	"left":        "21",
	"right":       "22",
	"center":      "23",
	"volume_up":   "24",
	"volume_down": "25",
	"power":       "26",
	"clear":       "28",
	"tab":         "61",
	"space":       "62",
	"enter":       "66",
	"delete":      "67",
	"backspace":   "67",
	"menu":        "82",
	"search":      "84",
	"recent":      "187",
	"app_switch":  "187",
	"wakeup":      "224",
	"sleep":       "223",
	"paste":       "279",
	"copy":        "278",
	"cut":         "277",
}

func resolveTarget(target string) (*UiNode, int, int, error) {
	t := strings.TrimSpace(target)
	if m := reCoord.FindStringSubmatch(t); len(m) == 3 {
		x, _ := strconv.Atoi(m[1])
		y, _ := strconv.Atoi(m[2])
		return nil, x, y, nil
	}

	if m := reRef.FindStringSubmatch(strings.ToLower(t)); len(m) == 2 {
		want := "@" + m[1]
		if st := loadState(); st != nil {
			for _, n := range st.Nodes {
				if strings.EqualFold(n.Ref, want) {
					cp := n
					return &cp, n.Center[0], n.Center[1], nil
				}
			}
		}
		return nil, 0, 0, fmt.Errorf("STALE_OR_MISSING_REF: 未找到 %s，请先重新执行 snapshot 获取最新编号", want)
	}

	snap, err := takeSnapshot(false, false, false)
	if err != nil {
		return nil, 0, 0, err
	}
	if strings.HasPrefix(t, "id:") {
		wantID := strings.ToLower(strings.TrimSpace(t[3:]))
		for _, n := range snap.Nodes {
			if strings.EqualFold(n.ResID, wantID) || strings.Contains(strings.ToLower(n.ResID), wantID) {
				cp := n
				return &cp, n.Center[0], n.Center[1], nil
			}
		}
		return nil, 0, 0, fmt.Errorf("未找到 resource-id 匹配 '%s' 的控件", wantID)
	}

	tLow := strings.ToLower(t)
	for _, n := range snap.Nodes {
		if strings.EqualFold(n.Label, t) {
			cp := n
			return &cp, n.Center[0], n.Center[1], nil
		}
	}
	for _, n := range snap.Nodes {
		if strings.Contains(strings.ToLower(n.Label), tLow) {
			cp := n
			return &cp, n.Center[0], n.Center[1], nil
		}
	}
	return nil, 0, 0, fmt.Errorf("未找到文本包含 '%s' 的控件（注意核对设备 Locale 语言）", target)
}

func doClick(target string, longClick, doubleClick bool) (map[string]interface{}, error) {
	node, x, y, err := resolveTarget(target)
	if err != nil {
		return nil, err
	}
	backend := "u2_local"
	if !longClick && !doubleClick {
		if err := u2Call("click", []interface{}{x, y}, nil); err != nil {
			backend = "input_tap"
			_, _, _ = runShell(fmt.Sprintf("input tap %d %d", x, y), 4*time.Second)
		}
	} else if doubleClick {
		backend = "input_tap"
		_, _, _ = runShell(fmt.Sprintf("input tap %d %d && sleep 0.08 && input tap %d %d", x, y, x, y), 4*time.Second)
	} else {
		backend = "input_swipe"
		_, _, _ = runShell(fmt.Sprintf("input swipe %d %d %d %d 800", x, y, x, y), 4*time.Second)
	}

	matched := fmt.Sprintf("coord(%d,%d)", x, y)
	if node != nil {
		matched = node.CompactLine()
	}
	action := "click"
	if doubleClick {
		action = "double_click"
	} else if longClick {
		action = "long_click"
	}
	return map[string]interface{}{
		"ok":      true,
		"action":  action,
		"target":  target,
		"matched": matched,
		"coords":  []int{x, y},
		"backend": backend,
	}, nil
}

func doSetValue(text, target string, clearFirst, pressEnter bool) (map[string]interface{}, error) {
	var node *UiNode
	x, y := -1, -1
	if target != "" {
		var err error
		node, x, y, err = resolveTarget(target)
		if err != nil {
			return nil, err
		}
	}

	method := ""
	// 通道 1：u2 ACTION_SET_TEXT
	if node != nil && node.ResID != "" && node.Package != "" {
		sel := map[string]interface{}{
			"mask":                   2097152,
			"childOrSibling":         []string{},
			"childOrSiblingSelector": []interface{}{},
			"resourceId":             node.Package + ":id/" + node.ResID,
		}
		var ok bool
		if clearFirst {
			if err := u2Call("setText", []interface{}{sel, text}, &ok); err == nil && ok {
				method = "u2_action_set_text"
			}
		}
	}

	// 通道 2：点击聚焦 + focused setText 或 剪贴板粘贴（原生支持中文）
	if method == "" {
		if x >= 0 && y >= 0 {
			_ = u2Call("click", []interface{}{x, y}, nil)
			time.Sleep(250 * time.Millisecond)
		}
		if clearFirst {
			focSel := map[string]interface{}{
				"mask":                   131072,
				"childOrSibling":         []string{},
				"childOrSiblingSelector": []interface{}{},
				"focused":                true,
			}
			var ok bool
			if err := u2Call("setText", []interface{}{focSel, text}, &ok); err == nil && ok {
				method = "u2_focused_set_text"
			}
		}
		if method == "" {
			if err := u2Call("setClipboard", []interface{}{nil, text}, nil); err == nil {
				if clearFirst {
					_, _, _ = runShell("input keycombination 113 29 && input keyevent 67", 3*time.Second)
				}
				time.Sleep(80 * time.Millisecond)
				_, _, _ = runShell("input keyevent 279", 3*time.Second)
				method = "clipboard_paste"
			}
		}
	}

	// 通道 3：纯 ASCII input text 兜底
	if method == "" {
		if x >= 0 && y >= 0 {
			_, _, _ = runShell(fmt.Sprintf("input tap %d %d", x, y), 3*time.Second)
			time.Sleep(200 * time.Millisecond)
		}
		safe := strings.ReplaceAll(text, "'", "")
		safe = strings.ReplaceAll(safe, " ", "%s")
		_, _, _ = runShell(fmt.Sprintf("input text '%s'", safe), 5*time.Second)
		method = "input_text_fallback"
	}

	if pressEnter {
		time.Sleep(100 * time.Millisecond)
		_, _, _ = runShell("input keyevent 66", 3*time.Second)
	}

	matched := "focused"
	if node != nil {
		matched = node.CompactLine()
	} else if x >= 0 {
		matched = fmt.Sprintf("coord(%d,%d)", x, y)
	}
	return map[string]interface{}{
		"ok":       true,
		"target":   nonEmpty(target, "(focused)"),
		"matched":  matched,
		"text_len": len([]rune(text)),
		"method":   method,
		"enter":    pressEnter,
	}, nil
}

func doSwipe(x1, y1, x2, y2, durationSec float64) map[string]interface{} {
	w, h := getScreenSize()
	conv := func(v float64, max int) int {
		if v >= 0 && v <= 1.0 {
			return int(v * float64(max))
		}
		return int(v)
	}
	px1, py1 := conv(x1, w), conv(y1, h)
	px2, py2 := conv(x2, w), conv(y2, h)
	ms := int(durationSec * 1000)
	if ms < 50 {
		ms = 50
	}
	_, _, _ = runShell(fmt.Sprintf("input swipe %d %d %d %d %d", px1, py1, px2, py2, ms), 5*time.Second)
	return map[string]interface{}{
		"ok":          true,
		"from":        []int{px1, py1},
		"to":          []int{px2, py2},
		"duration_ms": ms,
	}
}

func doScroll(direction string, steps int, toText string, maxSwipes int) (map[string]interface{}, error) {
	vecs := map[string][4]float64{
		"down":  {0.5, 0.78, 0.5, 0.25},
		"up":    {0.5, 0.25, 0.5, 0.78},
		"right": {0.82, 0.5, 0.18, 0.5},
		"left":  {0.18, 0.5, 0.82, 0.5},
	}
	v, ok := vecs[strings.ToLower(direction)]
	if !ok {
		return nil, errors.New("direction 仅支持 down/up/left/right")
	}
	if toText != "" {
		want := strings.ToLower(toText)
		for i := 0; i <= maxSwipes; i++ {
			snap, err := takeSnapshot(false, false, false)
			if err != nil {
				return nil, err
			}
			for _, n := range snap.Nodes {
				if strings.Contains(strings.ToLower(n.Label), want) {
					return map[string]interface{}{
						"ok":      true,
						"found":   true,
						"swipes":  i,
						"matched": n.CompactLine(),
						"ref":     n.Ref,
					}, nil
				}
			}
			if i < maxSwipes {
				doSwipe(v[0], v[1], v[2], v[3], 0.35)
				time.Sleep(350 * time.Millisecond)
			}
		}
		return map[string]interface{}{
			"ok":      false,
			"found":   false,
			"swipes":  maxSwipes,
			"to_text": toText,
		}, nil
	}
	if steps < 1 {
		steps = 1
	}
	for i := 0; i < steps; i++ {
		doSwipe(v[0], v[1], v[2], v[3], 0.32)
		if steps > 1 {
			time.Sleep(250 * time.Millisecond)
		}
	}
	return map[string]interface{}{"ok": true, "direction": direction, "steps": steps}, nil
}

func doWait(text string, timeoutSec float64, gone bool) (map[string]interface{}, error) {
	want := strings.ToLower(text)
	deadline := time.Now().Add(time.Duration(timeoutSec * float64(time.Second)))
	attempts := 0
	for {
		attempts++
		snap, err := takeSnapshot(false, false, false)
		if err != nil {
			return nil, err
		}
		var matched *UiNode
		for _, n := range snap.Nodes {
			if strings.Contains(strings.ToLower(n.Label), want) || strings.EqualFold(n.ResID, want) {
				cp := n
				matched = &cp
				break
			}
		}
		if !gone && matched != nil {
			return map[string]interface{}{
				"ok":       true,
				"found":    true,
				"attempts": attempts,
				"matched":  matched.CompactLine(),
				"ref":      matched.Ref,
			}, nil
		}
		if gone && matched == nil {
			return map[string]interface{}{"ok": true, "gone": true, "attempts": attempts}, nil
		}
		if time.Now().After(deadline) {
			return map[string]interface{}{
				"ok":       false,
				"timeout":  timeoutSec,
				"attempts": attempts,
				"text":     text,
				"gone":     gone,
			}, nil
		}
		time.Sleep(350 * time.Millisecond)
	}
}

var safePkgRe = regexp.MustCompile(`^[A-Za-z0-9_./$-]+$`)

func doLaunch(target string, stopFirst bool) (map[string]interface{}, error) {
	if !safePkgRe.MatchString(target) {
		return nil, errors.New("invalid package or component name")
	}
	pkg := target
	if idx := strings.IndexByte(target, '/'); idx > 0 {
		pkg = target[:idx]
	}
	if stopFirst {
		_, _, _ = runShell("am force-stop "+pkg, 4*time.Second)
		time.Sleep(200 * time.Millisecond)
	}
	var out, errStr string
	var rc int
	if strings.Contains(target, "/") {
		out, errStr, rc = runShell("am start -n "+target, 6*time.Second)
	} else {
		out, errStr, rc = runShell("monkey -p "+target+" -c android.intent.category.LAUNCHER 1", 6*time.Second)
	}
	return map[string]interface{}{
		"ok":     rc == 0,
		"target": target,
		"stdout": strings.TrimSpace(out),
		"stderr": strings.TrimSpace(errStr),
	}, nil
}

func doClipboard(action, text string) (map[string]interface{}, error) {
	if action == "set" {
		if err := u2Call("setClipboard", []interface{}{nil, text}, nil); err != nil {
			return nil, err
		}
		return map[string]interface{}{"ok": true, "action": "set", "len": len([]rune(text))}, nil
	}
	var val string
	if err := u2Call("getClipboard", []interface{}{}, &val); err != nil {
		return nil, err
	}
	return map[string]interface{}{"ok": true, "action": "get", "text": val}, nil
}

func doHealth() map[string]interface{} {
	model, serial := getModelAndSerial()
	locale := getLocale()
	w, h := getScreenSize()
	wake, locked := getWakeAndLock()
	tsIP := getTailscaleIP()
	bat, charging := getBatteryInfo()
	pkg, act := getCurrentApp()
	_, errJar := os.Stat(PersistU2Jar)
	return map[string]interface{}{
		"ok":             true,
		"serial":         serial,
		"model":          model,
		"locale":         locale,
		"tailscale_ip":   tsIP,
		"tailscale_up":   tsIP != "",
		"u2_alive":       u2Alive(),
		"u2_jar_persist": errJar == nil,
		"battery_level":  bat,
		"charging":       charging,
		"wakefulness":    wake,
		"keyguard_locked": locked,
		"screen_size":    []int{w, h},
		"package":        pkg,
		"activity":       act,
	}
}

func doGetSomBase64() (string, error) {
	p := filepath.Join(StateDir, "som.png")
	b, err := os.ReadFile(p)
	if err != nil {
		return "", err
	}
	out, _ := json.MarshalIndent(map[string]interface{}{
		"ok":         true,
		"path":       p,
		"bytes":      len(b),
		"base64_png": base64.StdEncoding.EncodeToString(b),
	}, "", "  ")
	return string(out), nil
}

func doCrashLog(pkgFilter string, lines int) map[string]interface{} {
	if lines <= 0 || lines > 200 {
		lines = 80
	}
	crashBuf, _, _ := runShell(fmt.Sprintf("logcat -b crash -d -t %d", lines), 5*time.Second)
	recentKill := ""
	if pkgFilter != "" && safePkgRe.MatchString(pkgFilter) {
		out, _, _ := runShell("logcat -d -t 500", 5*time.Second)
		var matched []string
		for _, l := range strings.Split(out, "\n") {
			if strings.Contains(l, pkgFilter) || (strings.Contains(l, "exited due to signal") && len(matched) > 0) {
				matched = append(matched, l)
			}
		}
		if len(matched) > lines {
			matched = matched[len(matched)-lines:]
		}
		recentKill = strings.Join(matched, "\n")
	}
	dbSummary, _, _ := runShell("dumpsys dropbox | grep -E 'data_app_crash|data_app_native_crash|SYSTEM_TOMBSTONE' | tail -n 10", 5*time.Second)
	return map[string]interface{}{
		"ok":               true,
		"package_filter":   pkgFilter,
		"crash_buffer":     strings.TrimSpace(crashBuf),
		"package_log_tail": strings.TrimSpace(recentKill),
		"dropbox_recent":   strings.TrimSpace(dbSummary),
	}
}
