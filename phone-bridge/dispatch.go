package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"
)

var allowedSubcommands = map[string]bool{
	"health":    true,
	"crashlog":  true,
	"modules":   true,
	"ls":        true,
	"stat":      true,
	"cat":       true,
	"find":      true,
	"current":   true,
	"snapshot":  true,
	"som":       true,
	"get-som":   true,
	"click":     true,
	"set-value": true,
	"scroll":    true,
	"swipe":     true,
	"key":       true,
	"wait":      true,
	"launch":    true,
	"clipboard": true,
	"version":   true,
}

func jsonOut(v interface{}) string {
	b, _ := json.MarshalIndent(v, "", "  ")
	return string(b)
}

func executeCommand(argv []string, stdinText string) (string, string, int) {
	if len(argv) == 0 {
		return "", "missing subcommand", 2
	}
	// 兼容前缀带 phone-remote
	if argv[0] == "phone-remote" || strings.HasSuffix(argv[0], "/phone-remote") {
		argv = argv[1:]
		if len(argv) == 0 {
			return "", "missing subcommand", 2
		}
	}

	sub := argv[0]
	args := argv[1:]
	if !allowedSubcommands[sub] {
		return "", fmt.Sprintf("REJECTED: subcommand '%s' is not in allowlist", sub), 126
	}

	switch sub {
	case "version":
		return jsonOut(map[string]interface{}{"ok": true, "version": "1.1.1", "arch": "linux/arm64"}) + "\n", "", 0

	case "modules":
		includeAll := false
		for _, a := range args {
			if a == "--all" || a == "-a" {
				includeAll = true
			}
		}
		res, err := doListModules(includeAll)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "ls":
		showAll := false
		limit := 500
		path := "/"
		var pos []string
		for i := 0; i < len(args); i++ {
			switch args[i] {
			case "-a", "--all":
				showAll = true
			case "-l", "-la", "-al":
				if strings.Contains(args[i], "a") {
					showAll = true
				}
			case "--limit":
				if i+1 < len(args) {
					i++
					limit, _ = strconv.Atoi(args[i])
				}
			default:
				pos = append(pos, args[i])
			}
		}
		if len(pos) >= 1 {
			path = pos[0]
		}
		res, err := doFSList(path, showAll, limit)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "stat":
		if len(args) < 1 {
			return "", "usage: stat <path>", 2
		}
		res, err := doFSStat(args[0])
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "cat":
		var offset, limit int64
		asBase64 := false
		var pos []string
		for i := 0; i < len(args); i++ {
			switch args[i] {
			case "--offset":
				if i+1 < len(args) {
					i++
					offset, _ = strconv.ParseInt(args[i], 10, 64)
				}
			case "--limit", "--max-bytes":
				if i+1 < len(args) {
					i++
					limit, _ = strconv.ParseInt(args[i], 10, 64)
				}
			case "--base64", "-b":
				asBase64 = true
			default:
				pos = append(pos, args[i])
			}
		}
		if len(pos) < 1 {
			return "", "usage: cat <path> [--offset N] [--limit N] [--base64]", 2
		}
		res, err := doFSCat(pos[0], offset, limit, asBase64)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "find":
		pattern := ""
		maxDepth, limit := 5, 200
		var pos []string
		for i := 0; i < len(args); i++ {
			switch args[i] {
			case "-name", "--name":
				if i+1 < len(args) {
					i++
					pattern = args[i]
				}
			case "--max-depth", "-maxdepth":
				if i+1 < len(args) {
					i++
					maxDepth, _ = strconv.Atoi(args[i])
				}
			case "--limit":
				if i+1 < len(args) {
					i++
					limit, _ = strconv.Atoi(args[i])
				}
			default:
				pos = append(pos, args[i])
			}
		}
		if len(pos) < 1 {
			return "", "usage: find <dir> [-name <glob>] [--max-depth 5] [--limit 200]", 2
		}
		res, err := doFSFind(pos[0], pattern, maxDepth, limit)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "health":
		return jsonOut(doHealth()) + "\n", "", 0

	case "crashlog":
		pkgFilter := ""
		lines := 80
		for i := 0; i < len(args); i++ {
			switch args[i] {
			case "-p", "--package":
				if i+1 < len(args) {
					i++
					pkgFilter = args[i]
				}
			case "-n", "--lines":
				if i+1 < len(args) {
					i++
					lines, _ = strconv.Atoi(args[i])
				}
			default:
				if pkgFilter == "" && !strings.HasPrefix(args[i], "-") {
					pkgFilter = args[i]
				}
			}
		}
		return jsonOut(doCrashLog(pkgFilter, lines)) + "\n", "", 0

	case "current":
		model, serial := getModelAndSerial()
		locale := getLocale()
		w, h := getScreenSize()
		wake, locked := getWakeAndLock()
		pkg, act := getCurrentApp()
		return jsonOut(map[string]interface{}{
			"serial":          serial,
			"model":           model,
			"locale":          locale,
			"package":         pkg,
			"activity":        act,
			"screen_size":     []int{w, h},
			"wakefulness":     wake,
			"keyguard_locked": locked,
		}), "", 0

	case "snapshot":
		interactive, sysui, diff, asJSON := false, false, false, false
		for _, a := range args {
			switch a {
			case "--interactive", "-i":
				interactive = true
			case "--systemui":
				sysui = true
			case "--diff":
				diff = true
			case "--json":
				asJSON = true
			}
		}
		snap, err := takeSnapshot(interactive, sysui, diff)
		if err != nil {
			return "", err.Error(), 1
		}
		if asJSON {
			return jsonOut(snap), "", 0
		}
		return snap.FormatText(diff) + "\n", "", 0

	case "som":
		outPath := ""
		raw, allNodes, noRefresh, includeB64 := false, false, false, false
		maxW := 720
		for i := 0; i < len(args); i++ {
			switch args[i] {
			case "-o", "--out":
				if i+1 < len(args) {
					i++
					outPath = args[i]
				}
			case "--raw":
				raw = true
			case "--all":
				allNodes = true
			case "--no-refresh":
				noRefresh = true
			case "--base64":
				includeB64 = true
			case "--max-width":
				if i+1 < len(args) {
					i++
					maxW, _ = strconv.Atoi(args[i])
				}
			}
		}
		res, err := generateSomScreenshot(outPath, !raw, !noRefresh, !allNodes, maxW, includeB64)
		if err != nil {
			return "", err.Error(), 1
		}
		if includeB64 {
			return jsonOut(res), "", 0
		}
		var sb strings.Builder
		fmt.Fprintf(&sb, "Image: %s\nSize: %dx%d (orig %dx%d) | SoM boxes: %d | %dms\n",
			res.Path, res.ImageSize[0], res.ImageSize[1], res.OrigSize[0], res.OrigSize[1], res.AnnotatedCount, res.ElapsedMs)
		if res.Snapshot != nil {
			sb.WriteString("\n")
			sb.WriteString(res.Snapshot.FormatText(false))
			sb.WriteString("\n")
		}
		return sb.String(), "", 0

	case "get-som":
		s, err := doGetSomBase64()
		if err != nil {
			return "", err.Error(), 1
		}
		return s + "\n", "", 0

	case "click":
		longC, doubleC := false, false
		var pos []string
		for _, a := range args {
			switch a {
			case "--long":
				longC = true
			case "--double":
				doubleC = true
			default:
				pos = append(pos, a)
			}
		}
		if len(pos) < 1 {
			return "", "usage: click <@eN|text|id:xxx|x,y> [--long] [--double]", 2
		}
		res, err := doClick(pos[0], longC, doubleC)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "set-value":
		target := ""
		appendMode, enter, useStdin := false, false, false
		var pos []string
		for i := 0; i < len(args); i++ {
			switch args[i] {
			case "-t", "--target":
				if i+1 < len(args) {
					i++
					target = args[i]
				}
			case "--append":
				appendMode = true
			case "--enter":
				enter = true
			case "--stdin":
				useStdin = true
			default:
				pos = append(pos, args[i])
			}
		}
		text := ""
		if useStdin {
			text = strings.TrimRight(stdinText, "\r\n")
			if target == "" && len(pos) >= 1 {
				target = pos[0]
			}
		} else if len(pos) == 1 {
			text = pos[0]
		} else if len(pos) >= 2 && target == "" {
			// 同时支持 set-value @e2 "文本" 与 set-value "文本" -t @e2
			if strings.HasPrefix(pos[0], "@") || strings.HasPrefix(pos[0], "id:") {
				target = pos[0]
				text = pos[1]
			} else {
				text = pos[0]
			}
		} else {
			return "", "usage: set-value <text> [-t @eN] [--enter] | set-value -t @eN --stdin", 2
		}
		res, err := doSetValue(text, target, !appendMode, enter)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "scroll":
		dir := "down"
		steps, maxSwipes := 1, 8
		toText := ""
		var pos []string
		for i := 0; i < len(args); i++ {
			switch args[i] {
			case "--steps":
				if i+1 < len(args) {
					i++
					steps, _ = strconv.Atoi(args[i])
				}
			case "--to-text":
				if i+1 < len(args) {
					i++
					toText = args[i]
				}
			case "--max-swipes":
				if i+1 < len(args) {
					i++
					maxSwipes, _ = strconv.Atoi(args[i])
				}
			default:
				pos = append(pos, args[i])
			}
		}
		if len(pos) >= 1 {
			dir = pos[0]
		}
		res, err := doScroll(dir, steps, toText, maxSwipes)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "swipe":
		dur := 0.3
		var pos []string
		for i := 0; i < len(args); i++ {
			if args[i] == "--duration" && i+1 < len(args) {
				i++
				dur, _ = strconv.ParseFloat(args[i], 64)
			} else {
				pos = append(pos, args[i])
			}
		}
		if len(pos) < 4 {
			return "", "usage: swipe <x1> <y1> <x2> <y2> [--duration 0.3]", 2
		}
		x1, _ := strconv.ParseFloat(pos[0], 64)
		y1, _ := strconv.ParseFloat(pos[1], 64)
		x2, _ := strconv.ParseFloat(pos[2], 64)
		y2, _ := strconv.ParseFloat(pos[3], 64)
		return jsonOut(doSwipe(x1, y1, x2, y2, dur)) + "\n", "", 0

	case "key":
		if len(args) < 1 {
			return "", "usage: key <home|back|recent|enter|delete|wakeup|paste|keycode>", 2
		}
		k := strings.ToLower(strings.TrimSpace(args[0]))
		code, ok := keyMap[k]
		if !ok {
			code = k
		}
		if _, err := strconv.Atoi(code); err != nil {
			return "", fmt.Sprintf("unknown key: %s", args[0]), 2
		}
		_, _, _ = runShell("input keyevent "+code, 3*time.Second)
		return jsonOut(map[string]interface{}{"ok": true, "key": args[0], "keycode": code}) + "\n", "", 0

	case "wait":
		timeout := 10.0
		gone := false
		var pos []string
		for i := 0; i < len(args); i++ {
			switch args[i] {
			case "--timeout":
				if i+1 < len(args) {
					i++
					timeout, _ = strconv.ParseFloat(args[i], 64)
				}
			case "--gone":
				gone = true
			default:
				pos = append(pos, args[i])
			}
		}
		if len(pos) < 1 {
			return "", "usage: wait <text> [--timeout 10] [--gone]", 2
		}
		res, err := doWait(pos[0], timeout, gone)
		if err != nil {
			return "", err.Error(), 1
		}
		rc := 0
		if okVal, _ := res["ok"].(bool); !okVal {
			rc = 1
		}
		return jsonOut(res) + "\n", "", rc

	case "launch":
		stopFirst := false
		var pos []string
		for _, a := range args {
			if a == "--stop" {
				stopFirst = true
			} else {
				pos = append(pos, a)
			}
		}
		if len(pos) < 1 {
			return "", "usage: launch <package|pkg/.Activity> [--stop]", 2
		}
		res, err := doLaunch(pos[0], stopFirst)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0

	case "clipboard":
		act := "get"
		text := ""
		useStdin := false
		var pos []string
		for _, a := range args {
			if a == "--stdin" {
				useStdin = true
			} else {
				pos = append(pos, a)
			}
		}
		if len(pos) >= 1 {
			act = pos[0]
		}
		if act == "set" {
			if useStdin {
				text = strings.TrimRight(stdinText, "\r\n")
			} else if len(pos) >= 2 {
				text = pos[1]
			} else {
				return "", "usage: clipboard set <text> | clipboard set --stdin", 2
			}
		}
		res, err := doClipboard(act, text)
		if err != nil {
			return "", err.Error(), 1
		}
		return jsonOut(res) + "\n", "", 0
	}

	return "", errors.New("unhandled command").Error(), 1
}
