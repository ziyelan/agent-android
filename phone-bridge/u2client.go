package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	BridgeDir       = "/data/adb/phone-bridge"
	PersistU2Jar    = "/data/adb/phone-bridge/u2.jar"
	RuntimeU2Jar    = "/data/local/tmp/u2.jar"
	StateDir        = "/data/adb/phone-bridge/state"
	U2Endpoint      = "http://127.0.0.1:9008"
	U2IdleStopAfter = 20 * time.Second
)

var (
	httpClient   = &http.Client{Timeout: 12 * time.Second}
	pingClient   = &http.Client{Timeout: 800 * time.Millisecond}
	u2TimerMu    sync.Mutex
	u2IdleTimer  *time.Timer
	daemonMode   bool
)

func stopU2Server() {
	_, _, _ = runShell("pkill -f com.wetest.uia2.Main 2>/dev/null || true", 3*time.Second)
}

func touchU2IdleTimer() {
	if !daemonMode {
		return
	}
	u2TimerMu.Lock()
	defer u2TimerMu.Unlock()
	if u2IdleTimer != nil {
		u2IdleTimer.Stop()
	}
	u2IdleTimer = time.AfterFunc(U2IdleStopAfter, func() {
		if u2Alive() {
			stopU2Server()
			appendLog([]string{"__u2_idle_release__"}, 0, 0, "auto-stopped u2.jar after 20s idle to release UiAutomation & hardware volume keys")
		}
	})
}

func runShell(cmd string, timeout time.Duration) (string, string, int) {
	ctxCmd := exec.Command("/system/bin/sh", "-c", cmd)
	var outBuf, errBuf bytes.Buffer
	ctxCmd.Stdout = &outBuf
	ctxCmd.Stderr = &errBuf

	done := make(chan error, 1)
	if err := ctxCmd.Start(); err != nil {
		return "", err.Error(), 1
	}
	go func() {
		done <- ctxCmd.Wait()
	}()

	select {
	case err := <-done:
		code := 0
		if err != nil {
			if exitErr, ok := err.(*exec.ExitError); ok {
				code = exitErr.ExitCode()
			} else {
				code = 1
			}
		}
		return outBuf.String(), errBuf.String(), code
	case <-time.After(timeout):
		_ = ctxCmd.Process.Kill()
		return outBuf.String(), "command timeout", 124
	}
}

func u2Alive() bool {
	resp, err := pingClient.Get(U2Endpoint + "/ping")
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return strings.TrimSpace(string(b)) == "pong"
}

func ensureU2Jar() error {
	stPersist, errP := os.Stat(PersistU2Jar)
	stRuntime, errR := os.Stat(RuntimeU2Jar)
	if errR == nil && stRuntime.Size() > 100000 {
		if errP != nil {
			// 同步备份一份到持久化目录
			if data, err := os.ReadFile(RuntimeU2Jar); err == nil {
				_ = os.WriteFile(PersistU2Jar, data, 0644)
			}
		}
		return nil
	}
	if errP != nil || stPersist.Size() < 100000 {
		return errors.New("u2.jar missing in /data/adb/phone-bridge/u2.jar")
	}
	data, err := os.ReadFile(PersistU2Jar)
	if err != nil {
		return err
	}
	if err := os.WriteFile(RuntimeU2Jar, data, 0644); err != nil {
		return err
	}
	_, _, _ = runShell("chown 2000:2000 /data/local/tmp/u2.jar && chmod 644 /data/local/tmp/u2.jar", 3*time.Second)
	return nil
}

func ensureU2Running() error {
	if u2Alive() {
		return nil
	}
	if err := ensureU2Jar(); err != nil {
		return err
	}
	// 以 shell (UID 2000) 身份在后台拉起 u2.jar，与标准 uiautomator2 权限模型一致，不依赖 adbd
	startCmd := "su 2000 -c 'CLASSPATH=/data/local/tmp/u2.jar nohup app_process / com.wetest.uia2.Main -p 9008 >/dev/null 2>&1 &' || (CLASSPATH=/data/local/tmp/u2.jar nohup app_process / com.wetest.uia2.Main -p 9008 >/dev/null 2>&1 &)"
	_, _, _ = runShell(startCmd, 4*time.Second)

	deadline := time.Now().Add(6 * time.Second)
	for time.Now().Before(deadline) {
		time.Sleep(250 * time.Millisecond)
		if u2Alive() {
			return nil
		}
	}
	return errors.New("u2 server failed to become ready on 127.0.0.1:9008")
}

type rpcReq struct {
	JSONRPC string      `json:"jsonrpc"`
	ID      int         `json:"id"`
	Method  string      `json:"method"`
	Params  interface{} `json:"params"`
}

type rpcResp struct {
	Result json.RawMessage `json:"result"`
	Error   *struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	} `json:"error"`
}

func u2Call(method string, params interface{}, out interface{}) error {
	if err := ensureU2Running(); err != nil {
		return err
	}
	touchU2IdleTimer()
	body, err := json.Marshal(rpcReq{
		JSONRPC: "2.0",
		ID:      1,
		Method:  method,
		Params:  params,
	})
	if err != nil {
		return err
	}
	resp, err := httpClient.Post(U2Endpoint+"/jsonrpc/0", "application/json", bytes.NewReader(body))
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return err
	}
	var parsed rpcResp
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return fmt.Errorf("invalid rpc json: %w", err)
	}
	if parsed.Error != nil {
		return fmt.Errorf("rpc error %d: %s", parsed.Error.Code, parsed.Error.Message)
	}
	if out != nil && len(parsed.Result) > 0 {
		return json.Unmarshal(parsed.Result, out)
	}
	return nil
}

func dumpHierarchyXML() (string, string, error) {
	var xmlStr string
	err := u2Call("dumpWindowHierarchy", []interface{}{false, 50}, &xmlStr)
	if err == nil && strings.Contains(xmlStr, "<hierarchy") && !strings.Contains(xmlStr, "<hierarchy rotation=\"0\" />") {
		return xmlStr, "u2_local", nil
	}
	// 二级降级：原生 uiautomator dump
	tmpFile := "/data/local/tmp/_phone_bridge_dump.xml"
	_, _, _ = runShell("uiautomator dump "+tmpFile, 12*time.Second)
	data, err2 := os.ReadFile(tmpFile)
	_ = os.Remove(tmpFile)
	if err2 == nil && strings.Contains(string(data), "<hierarchy") {
		return string(data), "uiautomator_fallback", nil
	}
	if err != nil {
		return "", "", fmt.Errorf("u2 failed (%v) and fallback failed (%v)", err, err2)
	}
	return "", "", errors.New("empty hierarchy returned")
}

var (
	reSize    = regexp.MustCompile(`(\d+)x(\d+)`)
	reResumed = regexp.MustCompile(`(?:topResumedActivity=|mResumedActivity:\s*|ResumedActivity:\s*)ActivityRecord\{[^ ]+ [^ ]+ ([^/]+)/([^ }]+)`)
	reFocus   = regexp.MustCompile(`mCurrentFocus=Window\{[^ ]+ [^ ]+ ([^/]+)/([^ }]+)`)
	reWake    = regexp.MustCompile(`mWakefulness=(\w+)`)
	reLock    = regexp.MustCompile(`mShowingLockscreen=(true|false)|isStatusBarKeyguard=(true|false)|mKeyguardShowing=(true|false)`)
	reTsIP    = regexp.MustCompile(`inet (100\.\d+\.\d+\.\d+)/\d+`)
	reBatLvl  = regexp.MustCompile(`level:\s*(\d+)`)
)

func getScreenSize() (int, int) {
	out, _, _ := runShell("wm size", 3*time.Second)
	matches := reSize.FindAllStringSubmatch(out, -1)
	if len(matches) > 0 {
		m := matches[len(matches)-1]
		w, _ := strconv.Atoi(m[1])
		h, _ := strconv.Atoi(m[2])
		if w > 0 && h > 0 {
			return w, h
		}
	}
	return 1080, 2404
}

func getCurrentApp() (string, string) {
	out, _, _ := runShell("dumpsys activity activities", 4*time.Second)
	if m := reResumed.FindStringSubmatch(out); len(m) == 3 {
		return m[1], m[2]
	}
	out2, _, _ := runShell("dumpsys window windows", 4*time.Second)
	if m := reFocus.FindStringSubmatch(out2); len(m) == 3 {
		return m[1], m[2]
	}
	return "", ""
}

func getLocale() string {
	out, _, _ := runShell("getprop persist.sys.locale", 2*time.Second)
	s := strings.TrimSpace(out)
	if s == "" {
		out2, _, _ := runShell("getprop ro.product.locale", 2*time.Second)
		s = strings.TrimSpace(out2)
	}
	return s
}

func getModelAndSerial() (string, string) {
	m, _, _ := runShell("getprop ro.product.model", 2*time.Second)
	s, _, _ := runShell("getprop ro.serialno", 2*time.Second)
	return strings.TrimSpace(m), strings.TrimSpace(s)
}

func getWakeAndLock() (string, bool) {
	pOut, _, _ := runShell("dumpsys power", 3*time.Second)
	wake := "Unknown"
	if m := reWake.FindStringSubmatch(pOut); len(m) == 2 {
		wake = m[1]
	}
	wOut, _, _ := runShell("dumpsys window policy", 3*time.Second)
	locked := false
	for _, m := range reLock.FindAllStringSubmatch(wOut, -1) {
		for _, g := range m[1:] {
			if g == "true" {
				locked = true
			}
		}
	}
	return wake, locked
}

func getTailscaleIP() string {
	out, _, _ := runShell("ip -4 addr show dev tailscale0 2>/dev/null || ip -4 addr show", 2*time.Second)
	if m := reTsIP.FindStringSubmatch(out); len(m) == 2 {
		return m[1]
	}
	return ""
}

func getBatteryInfo() (int, bool) {
	out, _, _ := runShell("dumpsys battery", 3*time.Second)
	lvl := -1
	if m := reBatLvl.FindStringSubmatch(out); len(m) == 2 {
		lvl, _ = strconv.Atoi(m[1])
	}
	charging := strings.Contains(out, "AC powered: true") ||
		strings.Contains(out, "USB powered: true") ||
		strings.Contains(out, "Wireless powered: true")
	return lvl, charging
}
