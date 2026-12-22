package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/binary"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
	"unicode"

	"golang.org/x/crypto/ssh"
)

var logMu sync.Mutex

func redactArgv(argv []string) []string {
	if len(argv) == 0 {
		return argv
	}
	start := 0
	if argv[0] == "phone-remote" || strings.HasSuffix(argv[0], "/phone-remote") {
		start = 1
	}
	if start >= len(argv) {
		return argv
	}
	sub := argv[start]
	if sub != "set-value" && sub != "clipboard" {
		return argv
	}
	out := make([]string, 0, len(argv))
	out = append(out, argv[:start+1]...)
	skipNext := false
	for _, tok := range argv[start+1:] {
		if skipNext {
			out = append(out, tok)
			skipNext = false
			continue
		}
		if strings.HasPrefix(tok, "-") {
			out = append(out, tok)
			if tok == "-t" || tok == "--target" {
				skipNext = true
			}
			continue
		}
		if tok == "get" || tok == "set" || strings.HasPrefix(tok, "@") || strings.HasPrefix(tok, "id:") {
			out = append(out, tok)
		} else {
			out = append(out, fmt.Sprintf("<redacted:%dchars>", len([]rune(tok))))
		}
	}
	return out
}

func appendLog(argv []string, exitCode int, elapsedMs int64, note string) {
	logMu.Lock()
	defer logMu.Unlock()
	_ = os.MkdirAll(BridgeDir, 0700)
	fp := filepath.Join(BridgeDir, "bridge.log")
	f, err := os.OpenFile(fp, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0600)
	if err != nil {
		return
	}
	defer f.Close()
	safe, _ := json.Marshal(redactArgv(argv))
	line := fmt.Sprintf("%s | exit=%d | %dms | argv=%s", time.Now().Format("2006-01-02 15:04:05"), exitCode, elapsedMs, string(safe))
	if note != "" {
		line += " | " + note
	}
	_, _ = f.WriteString(line + "\n")
}

func splitCommandLine(cmd string) []string {
	var args []string
	var cur strings.Builder
	inSingle, inDouble, escaped := false, false, false
	hasToken := false

	for _, r := range cmd {
		if escaped {
			cur.WriteRune(r)
			escaped = false
			hasToken = true
			continue
		}
		if r == '\\' && !inSingle {
			escaped = true
			hasToken = true
			continue
		}
		if r == '\'' && !inDouble {
			inSingle = !inSingle
			hasToken = true
			continue
		}
		if r == '"' && !inSingle {
			inDouble = !inDouble
			hasToken = true
			continue
		}
		if unicode.IsSpace(r) && !inSingle && !inDouble {
			if hasToken {
				args = append(args, cur.String())
				cur.Reset()
				hasToken = false
			}
			continue
		}
		cur.WriteRune(r)
		hasToken = true
	}
	if hasToken {
		args = append(args, cur.String())
	}
	return args
}

func loadOrCreateHostSigner(keyPath string) (ssh.Signer, error) {
	if raw, err := os.ReadFile(keyPath); err == nil {
		if signer, err2 := ssh.ParsePrivateKey(raw); err2 == nil {
			return signer, nil
		}
	}
	_, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	block, err := ssh.MarshalPrivateKey(priv, "")
	if err != nil {
		return nil, err
	}
	pemBytes := pem.EncodeToMemory(block)
	_ = os.MkdirAll(filepath.Dir(keyPath), 0700)
	if err := os.WriteFile(keyPath, pemBytes, 0600); err != nil {
		return nil, err
	}
	return ssh.NewSignerFromKey(priv)
}

func loadAuthorizedKeys(path string) (map[string]bool, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	allowed := map[string]bool{}
	rest := raw
	for len(bytes.TrimSpace(rest)) > 0 {
		pub, _, _, next, err := ssh.ParseAuthorizedKey(rest)
		if err != nil {
			// 按行回退解析
			lines := bytes.Split(rest, []byte("\n"))
			if len(lines) <= 1 {
				break
			}
			rest = bytes.Join(lines[1:], []byte("\n"))
			continue
		}
		allowed[string(pub.Marshal())] = true
		rest = next
	}
	return allowed, nil
}

func runServer(listenAddr string) int {
	hostKeyPath := filepath.Join(BridgeDir, "host_ed25519_key")
	authKeysPath := filepath.Join(BridgeDir, "authorized_keys")

	signer, err := loadOrCreateHostSigner(hostKeyPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "host key error: %v\n", err)
		return 1
	}

	cfg := &ssh.ServerConfig{
		NoClientAuth: false,
		PublicKeyCallback: func(c ssh.ConnMetadata, pubKey ssh.PublicKey) (*ssh.Permissions, error) {
			keys, err := loadAuthorizedKeys(authKeysPath)
			if err != nil {
				return nil, err
			}
			if keys[string(pubKey.Marshal())] {
				return &ssh.Permissions{}, nil
			}
			return nil, fmt.Errorf("unauthorized key for %s", c.User())
		},
	}
	cfg.AddHostKey(signer)

	ln, err := net.Listen("tcp", listenAddr)
	if err != nil {
		fmt.Fprintf(os.Stderr, "listen error: %v\n", err)
		return 1
	}
	appendLog([]string{"__daemon_start__"}, 0, 0, "listen="+listenAddr)

	for {
		tcpConn, err := ln.Accept()
		if err != nil {
			continue
		}
		go handleConn(tcpConn, cfg)
	}
}

func handleConn(tcpConn net.Conn, cfg *ssh.ServerConfig) {
	defer tcpConn.Close()
	_ = tcpConn.SetDeadline(time.Now().Add(75 * time.Second))

	sshConn, chans, reqs, err := ssh.NewServerConn(tcpConn, cfg)
	if err != nil {
		return
	}
	defer sshConn.Close()
	go ssh.DiscardRequests(reqs)

	for newChan := range chans {
		if newChan.ChannelType() != "session" {
			_ = newChan.Reject(ssh.UnknownChannelType, "only session channel allowed")
			continue
		}
		ch, requests, err := newChan.Accept()
		if err != nil {
			continue
		}
		go handleSession(ch, requests)
	}
}

func handleSession(ch ssh.Channel, requests <-chan *ssh.Request) {
	defer ch.Close()
	for req := range requests {
		switch req.Type {
		case "env":
			if req.WantReply {
				_ = req.Reply(true, nil)
			}
		case "exec":
			if len(req.Payload) < 4 {
				if req.WantReply {
					_ = req.Reply(false, nil)
				}
				return
			}
			n := binary.BigEndian.Uint32(req.Payload[:4])
			if int(4+n) > len(req.Payload) {
				if req.WantReply {
					_ = req.Reply(false, nil)
				}
				return
			}
			cmdStr := string(req.Payload[4 : 4+n])
			if req.WantReply {
				_ = req.Reply(true, nil)
			}

			argv := splitCommandLine(cmdStr)
			needStdin := false
			for _, a := range argv {
				if a == "--stdin" {
					needStdin = true
					break
				}
			}
			stdinText := ""
			if needStdin {
				rawIn, _ := io.ReadAll(io.LimitReader(ch, 256*1024))
				stdinText = string(rawIn)
			}

			t0 := time.Now()
			stdoutStr, stderrStr, exitCode := executeCommand(argv, stdinText)
			elapsed := time.Since(t0).Milliseconds()
			note := ""
			if needStdin {
				note = fmt.Sprintf("stdin=%dB", len(stdinText))
			}
			appendLog(argv, exitCode, elapsed, note)

			if stdoutStr != "" {
				_, _ = io.WriteString(ch, stdoutStr)
			}
			if stderrStr != "" {
				if !strings.HasSuffix(stderrStr, "\n") {
					stderrStr += "\n"
				}
				_, _ = io.WriteString(ch.Stderr(), stderrStr)
			}

			statusBuf := make([]byte, 4)
			binary.BigEndian.PutUint32(statusBuf, uint32(exitCode))
			_, _ = ch.SendRequest("exit-status", false, statusBuf)
			return

		default:
			// 拒绝交互式 shell / pty-req / subsystem 等非受控请求
			if req.WantReply {
				_ = req.Reply(false, nil)
			}
			if req.Type == "shell" {
				_, _ = io.WriteString(ch.Stderr(), "interactive shell disabled; pass a phone-remote subcommand\n")
				statusBuf := make([]byte, 4)
				binary.BigEndian.PutUint32(statusBuf, 126)
				_, _ = ch.SendRequest("exit-status", false, statusBuf)
				return
			}
		}
	}
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "Usage: phone-remote <serve|health|crashlog|modules|ls|stat|cat|find|current|snapshot|som|get-som|click|set-value|scroll|swipe|key|wait|launch|clipboard|version> [args...]")
		os.Exit(2)
	}
	if os.Args[1] == "serve" {
		daemonMode = true
		addr := ":8022"
		if len(os.Args) >= 3 {
			addr = os.Args[2]
		}
		os.Exit(runServer(addr))
	}

	needStdin := false
	for _, a := range os.Args[1:] {
		if a == "--stdin" {
			needStdin = true
			break
		}
	}
	stdinText := ""
	if needStdin {
		b, _ := io.ReadAll(io.LimitReader(os.Stdin, 256*1024))
		stdinText = string(b)
	}
	t0 := time.Now()
	outStr, errStr, code := executeCommand(os.Args[1:], stdinText)
	appendLog(os.Args[1:], code, time.Since(t0).Milliseconds(), "cli")
	if outStr != "" {
		fmt.Print(outStr)
	}
	if errStr != "" {
		if !strings.HasSuffix(errStr, "\n") {
			errStr += "\n"
		}
		fmt.Fprint(os.Stderr, errStr)
	}
	os.Exit(code)
}
