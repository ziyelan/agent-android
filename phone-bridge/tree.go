package main

import (
	"encoding/json"
	"encoding/xml"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type UiNode struct {
	Ref        string   `json:"ref"`
	Role       string   `json:"role"`
	Label      string   `json:"label"`
	ResID      string   `json:"res_id"`
	ClassName  string   `json:"class_name"`
	Package    string   `json:"package"`
	Bounds     [4]int   `json:"bounds"`
	Center     [2]int   `json:"center"`
	Flags      []string `json:"flags"`
	Clickable  bool     `json:"clickable"`
	Editable   bool     `json:"editable"`
	Scrollable bool     `json:"scrollable"`
	Checkable  bool     `json:"checkable"`
	Checked    bool     `json:"checked"`
	Enabled    bool     `json:"enabled"`
}

func (n UiNode) CompactLine() string {
	parts := []string{fmt.Sprintf("%s [%s]", n.Ref, n.Role)}
	if n.Label != "" {
		clean := strings.TrimSpace(strings.ReplaceAll(n.Label, "\n", " "))
		runes := []rune(clean)
		if len(runes) > 64 {
			clean = string(runes[:61]) + "..."
		}
		parts = append(parts, fmt.Sprintf("%q", clean))
	}
	if n.ResID != "" {
		parts = append(parts, "id="+n.ResID)
	}
	if len(n.Flags) > 0 {
		parts = append(parts, "("+strings.Join(n.Flags, ",")+")")
	}
	parts = append(parts, fmt.Sprintf("@(%d,%d)", n.Center[0], n.Center[1]))
	return strings.Join(parts, " ")
}

type SnapshotResult struct {
	Serial       string   `json:"serial"`
	Model        string   `json:"model"`
	Locale       string   `json:"locale"`
	ScreenSize   [2]int   `json:"screen_size"`
	Package      string   `json:"package"`
	Activity     string   `json:"activity"`
	Backend      string   `json:"backend"`
	ElapsedMs    int64    `json:"elapsed_ms"`
	RawNodeCount int      `json:"raw_node_count"`
	Nodes        []UiNode `json:"nodes"`
	DiffLines    []string `json:"diff_lines,omitempty"`
}

func (s SnapshotResult) FormatText(includeDiff bool) string {
	header := fmt.Sprintf(
		"Device: %s (%s) | Locale: %s | Screen: %dx%d | Backend: %s (%dms)\nApp: %s / %s\nNodes: %d kept / %d raw",
		s.Serial, s.Model, s.Locale, s.ScreenSize[0], s.ScreenSize[1], s.Backend, s.ElapsedMs,
		nonEmpty(s.Package, "unknown"), nonEmpty(s.Activity, "unknown"),
		len(s.Nodes), s.RawNodeCount,
	)
	if includeDiff && len(s.DiffLines) > 0 {
		return header + "\n--- DIFF vs previous snapshot ---\n" + strings.Join(s.DiffLines, "\n")
	}
	if len(s.Nodes) == 0 {
		return header + "\n(无可用无障碍控件，请调用 som 走带编号红框视觉兜底)"
	}
	lines := make([]string, 0, len(s.Nodes))
	for _, n := range s.Nodes {
		lines = append(lines, n.CompactLine())
	}
	return header + "\n" + strings.Join(lines, "\n")
}

func nonEmpty(v, def string) string {
	if v == "" {
		return def
	}
	return v
}

type rawXMLNode struct {
	Attrs    map[string]string
	Children []*rawXMLNode
}

func parseXMLTree(xmlStr string) (*rawXMLNode, int, error) {
	dec := xml.NewDecoder(strings.NewReader(xmlStr))
	root := &rawXMLNode{Attrs: map[string]string{}}
	stack := []*rawXMLNode{root}
	count := 0

	for {
		tok, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			break
		}
		switch t := tok.(type) {
		case xml.StartElement:
			if t.Name.Local == "node" {
				count++
				attrs := make(map[string]string, len(t.Attr))
				for _, a := range t.Attr {
					attrs[a.Name.Local] = a.Value
				}
				n := &rawXMLNode{Attrs: attrs}
				parent := stack[len(stack)-1]
				parent.Children = append(parent.Children, n)
				stack = append(stack, n)
			}
		case xml.EndElement:
			if t.Name.Local == "node" && len(stack) > 1 {
				stack = stack[:len(stack)-1]
			}
		}
	}
	return root, count, nil
}

var reBounds = regexp.MustCompile(`\[(\d+),(\d+)\]\[(\d+),(\d+)\]`)

var roleMap = map[string]string{
	"EditText":                "input",
	"AutoCompleteTextView":    "input",
	"MultiAutoCompleteTextView": "input",
	"Button":                  "button",
	"MaterialButton":          "button",
	"ImageButton":             "icon_btn",
	"FloatingActionButton":    "fab",
	"Switch":                  "switch",
	"SwitchCompat":            "switch",
	"MaterialSwitch":          "switch",
	"CheckBox":                "checkbox",
	"RadioButton":             "radio",
	"ToggleButton":            "toggle",
	"SeekBar":                 "slider",
	"TextView":                "text",
	"ImageView":               "icon",
	"RecyclerView":            "list",
	"ListView":                "list",
	"ScrollView":              "scroll",
	"NestedScrollView":        "scroll",
	"HorizontalScrollView":    "hscroll",
	"WebView":                 "webview",
	"Tab":                     "tab",
}

func parseBounds(raw string) ([4]int, bool) {
	m := reBounds.FindStringSubmatch(raw)
	if len(m) != 5 {
		return [4]int{}, false
	}
	x1, _ := strconv.Atoi(m[1])
	y1, _ := strconv.Atoi(m[2])
	x2, _ := strconv.Atoi(m[3])
	y2, _ := strconv.Atoi(m[4])
	if x2 <= x1 || y2 <= y1 {
		return [4]int{}, false
	}
	return [4]int{x1, y1, x2, y2}, true
}

func shortResID(id string) string {
	if idx := strings.Index(id, ":id/"); idx >= 0 {
		return id[idx+4:]
	}
	if idx := strings.Index(id, "/"); idx >= 0 {
		return id[idx+1:]
	}
	return id
}

func shortRole(cls string, editable, checkable, scrollable bool) string {
	short := cls
	if idx := strings.LastIndex(cls, "."); idx >= 0 {
		short = cls[idx+1:]
	}
	if short == "" {
		short = "view"
	}
	if editable {
		return "input"
	}
	if r, ok := roleMap[short]; ok {
		return r
	}
	if checkable {
		return "toggle"
	}
	if scrollable {
		return "scroll"
	}
	return strings.ToLower(short)
}

func hasInteractiveChild(n *rawXMLNode) bool {
	for _, c := range n.Children {
		cls := c.Attrs["class"]
		if c.Attrs["clickable"] == "true" || c.Attrs["checkable"] == "true" || strings.Contains(cls, "EditText") {
			return true
		}
		if hasInteractiveChild(c) {
			return true
		}
	}
	return false
}

func collectDescendantText(n *rawXMLNode, out *[]string) {
	for _, c := range n.Children {
		if len(*out) >= 3 {
			return
		}
		t := strings.TrimSpace(c.Attrs["text"])
		if t == "" {
			t = strings.TrimSpace(c.Attrs["content-desc"])
		}
		if t != "" {
			exists := false
			for _, ex := range *out {
				if ex == t {
					exists = true
					break
				}
			}
			if !exists {
				*out = append(*out, t)
			}
		}
		collectDescendantText(c, out)
	}
}

func markConsumed(n *rawXMLNode, consumed map[*rawXMLNode]bool) {
	for _, c := range n.Children {
		consumed[c] = true
		markConsumed(c, consumed)
	}
}

func extractNodes(xmlStr string, screenW, screenH int, interactiveOnly, includeSystemUI bool) ([]UiNode, int) {
	root, rawCount, _ := parseXMLTree(xmlStr)
	var kept []UiNode
	seen := map[string]bool{}
	consumed := map[*rawXMLNode]bool{}

	var walk func(n *rawXMLNode)
	walk = func(n *rawXMLNode) {
		if n != root && !consumed[n] {
			pkg := n.Attrs["package"]
			if includeSystemUI || pkg != "com.android.systemui" {
				if b, ok := parseBounds(n.Attrs["bounds"]); ok {
					x1, y1, x2, y2 := b[0], b[1], b[2], b[3]
					if x2 > 0 && y2 > 0 && x1 < screenW && y1 < screenH {
						bw, bh := x2-x1, y2-y1
						isFull := float64(bw) >= float64(screenW)*0.96 && float64(bh) >= float64(screenH)*0.92
						text := strings.TrimSpace(n.Attrs["text"])
						desc := strings.TrimSpace(n.Attrs["content-desc"])
						resID := shortResID(n.Attrs["resource-id"])
						cls := n.Attrs["class"]

						clickable := n.Attrs["clickable"] == "true"
						longClick := n.Attrs["long-clickable"] == "true"
						checkable := n.Attrs["checkable"] == "true"
						checked := n.Attrs["checked"] == "true"
						scrollable := n.Attrs["scrollable"] == "true"
						enabled := n.Attrs["enabled"] != "false"
						focused := n.Attrs["focused"] == "true"
						selected := n.Attrs["selected"] == "true"
						password := n.Attrs["password"] == "true"
						editable := strings.Contains(cls, "EditText") || strings.Contains(cls, "AutoCompleteTextView") || n.Attrs["editable"] == "true"

						label := text
						if label == "" {
							label = desc
						}
						isInteractive := clickable || longClick || checkable || editable

						if clickable && label == "" && !isFull && !hasInteractiveChild(n) {
							var sub []string
							collectDescendantText(n, &sub)
							if len(sub) > 0 {
								label = strings.Join(sub, " | ")
								markConsumed(n, consumed)
							}
						}

						keep := true
						if isFull && label == "" && !editable {
							keep = false
						} else if interactiveOnly {
							keep = isInteractive || scrollable
						} else {
							keep = isInteractive || label != "" || scrollable
						}
						if scrollable && !isInteractive && label == "" && resID == "" {
							keep = false
						}

						sig := fmt.Sprintf("%d,%d,%d,%d,%s", x1, y1, x2, y2, label)
						if keep && !seen[sig] {
							seen[sig] = true
							var flags []string
							if clickable {
								flags = append(flags, "click")
							}
							if longClick && !clickable {
								flags = append(flags, "long")
							}
							if editable {
								flags = append(flags, "edit")
							}
							if checkable {
								if checked {
									flags = append(flags, "checked")
								} else {
									flags = append(flags, "unchecked")
								}
							}
							if scrollable {
								flags = append(flags, "scroll")
							}
							if focused {
								flags = append(flags, "focused")
							}
							if selected {
								flags = append(flags, "selected")
							}
							if password {
								flags = append(flags, "pwd")
							}
							if !enabled {
								flags = append(flags, "disabled")
							}
							cx := clamp((x1+x2)/2, 0, screenW-1)
							cy := clamp((y1+y2)/2, 0, screenH-1)
							kept = append(kept, UiNode{
								Ref:        fmt.Sprintf("@e%d", len(kept)+1),
								Role:       shortRole(cls, editable, checkable, scrollable),
								Label:      label,
								ResID:      resID,
								ClassName:  cls,
								Package:    pkg,
								Bounds:     b,
								Center:     [2]int{cx, cy},
								Flags:      flags,
								Clickable:  clickable,
								Editable:   editable,
								Scrollable: scrollable,
								Checkable:  checkable,
								Checked:    checked,
								Enabled:    enabled,
							})
						}
					}
				}
			}
		}
		for _, c := range n.Children {
			walk(c)
		}
	}
	walk(root)

	if len(kept) == 0 && !includeSystemUI && rawCount > 0 {
		return extractNodes(xmlStr, screenW, screenH, interactiveOnly, true)
	}
	return kept, rawCount
}

func clamp(v, lo, hi int) int {
	if v < lo {
		return lo
	}
	if v > hi {
		return hi
	}
	return v
}

type savedState struct {
	Serial       string   `json:"serial"`
	Model        string   `json:"model"`
	Locale       string   `json:"locale"`
	ScreenSize   [2]int   `json:"screen_size"`
	Package      string   `json:"package"`
	Activity     string   `json:"activity"`
	Timestamp    int64    `json:"timestamp"`
	Nodes        []UiNode `json:"nodes"`
	CurrentLines []string `json:"current_lines"`
}

func stateFilePath() string {
	_ = os.MkdirAll(StateDir, 0700)
	return filepath.Join(StateDir, "state.json")
}

func loadState() *savedState {
	b, err := os.ReadFile(stateFilePath())
	if err != nil {
		return nil
	}
	var st savedState
	if err := json.Unmarshal(b, &st); err != nil {
		return nil
	}
	return &st
}

func saveState(snap SnapshotResult) {
	lines := make([]string, 0, len(snap.Nodes))
	for _, n := range snap.Nodes {
		lines = append(lines, n.CompactLine())
	}
	st := savedState{
		Serial:       snap.Serial,
		Model:        snap.Model,
		Locale:       snap.Locale,
		ScreenSize:   snap.ScreenSize,
		Package:      snap.Package,
		Activity:     snap.Activity,
		Timestamp:    time.Now().Unix(),
		Nodes:        snap.Nodes,
		CurrentLines: lines,
	}
	if b, err := json.MarshalIndent(st, "", "  "); err == nil {
		_ = os.WriteFile(stateFilePath(), b, 0600)
	}
}

func stripRef(line string) string {
	if strings.HasPrefix(line, "@e") {
		if idx := strings.IndexByte(line, ' '); idx > 0 {
			return line[idx+1:]
		}
	}
	return line
}

func takeSnapshot(interactiveOnly, includeSystemUI, diff bool) (SnapshotResult, error) {
	t0 := time.Now()
	w, h := getScreenSize()
	model, serial := getModelAndSerial()
	locale := getLocale()
	pkg, act := getCurrentApp()
	xmlStr, backend, err := dumpHierarchyXML()
	if err != nil {
		return SnapshotResult{}, err
	}
	nodes, rawCount := extractNodes(xmlStr, w, h, interactiveOnly, includeSystemUI)

	var diffLines []string
	if diff {
		prev := loadState()
		prevSigs := map[string]bool{}
		var prevLines []string
		if prev != nil {
			prevLines = prev.CurrentLines
			for _, l := range prevLines {
				prevSigs[stripRef(l)] = true
			}
		}
		currLines := make([]string, 0, len(nodes))
		currSigs := map[string]bool{}
		for _, n := range nodes {
			l := n.CompactLine()
			currLines = append(currLines, l)
			currSigs[stripRef(l)] = true
		}
		for _, l := range currLines {
			if !prevSigs[stripRef(l)] {
				diffLines = append(diffLines, "+ "+l)
			}
		}
		for _, l := range prevLines {
			if !currSigs[stripRef(l)] {
				diffLines = append(diffLines, "- "+l)
			}
		}
		if len(diffLines) == 0 {
			diffLines = append(diffLines, "(页面无控件变化)")
		}
	}

	snap := SnapshotResult{
		Serial:       serial,
		Model:        model,
		Locale:       locale,
		ScreenSize:   [2]int{w, h},
		Package:      pkg,
		Activity:     act,
		Backend:      backend,
		ElapsedMs:    time.Since(t0).Milliseconds(),
		RawNodeCount: rawCount,
		Nodes:        nodes,
		DiffLines:    diffLines,
	}
	saveState(snap)
	return snap, nil
}
