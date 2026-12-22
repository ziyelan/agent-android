package main

import (
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

const (
	defaultCatLimit = 256 * 1024
	maxCatLimit     = 2 * 1024 * 1024
)

var sensitiveFileNames = map[string]bool{
	"host_ed25519_key": true,
	"host_rsa_key":     true,
	"host_ecdsa_key":   true,
	"authorized_keys":  true,
	"id_rsa":           true,
	"id_ed25519":       true,
	"id_ecdsa":         true,
	"id_dsa":           true,
}

var sensitiveKeyExts = map[string]bool{
	".key":      true,
	".pem":      true,
	".p12":      true,
	".pfx":      true,
	".jks":      true,
	".keystore": true,
}

func isSensitiveSinglePath(p string) (bool, string) {
	cleaned := filepath.ToSlash(filepath.Clean(p))
	lower := strings.ToLower(cleaned)
	base := strings.ToLower(filepath.Base(cleaned))

	if sensitiveFileNames[base] {
		return true, fmt.Sprintf("sensitive credential file '%s'", base)
	}
	if strings.HasPrefix(lower, strings.ToLower(filepath.ToSlash(BridgeDir))+"/") {
		if strings.Contains(base, "key") || sensitiveKeyExts[strings.ToLower(filepath.Ext(base))] {
			return true, "phone-bridge key material"
		}
	}
	if strings.HasPrefix(lower, "/data/adb/") || strings.Contains(lower, "/.ssh/") {
		if sensitiveKeyExts[strings.ToLower(filepath.Ext(base))] || strings.HasPrefix(base, "host_") && strings.HasSuffix(base, "_key") {
			return true, "private key or keystore under sensitive directory"
		}
	}
	return false, ""
}

func checkPathAllowed(path string) error {
	if blocked, reason := isSensitiveSinglePath(path); blocked {
		return fmt.Errorf("access denied: %s is blocked (%s)", path, reason)
	}
	if resolved, err := filepath.EvalSymlinks(path); err == nil && resolved != "" {
		if blocked, reason := isSensitiveSinglePath(resolved); blocked {
			return fmt.Errorf("access denied: %s resolves to blocked path (%s)", path, reason)
		}
	}
	return nil
}

type FileEntry struct {
	Name   string `json:"name"`
	Type   string `json:"type"`
	Mode   string `json:"mode"`
	Size   int64  `json:"size"`
	Mtime  string `json:"mtime"`
	Target string `json:"target,omitempty"`
}

func modeType(m fs.FileMode) string {
	switch {
	case m&os.ModeSymlink != 0:
		return "symlink"
	case m.IsDir():
		return "dir"
	case m.IsRegular():
		return "file"
	default:
		return "other"
	}
}

func doFSList(path string, showAll bool, limit int) (map[string]interface{}, error) {
	if path == "" {
		path = "/"
	}
	if limit <= 0 || limit > 2000 {
		limit = 500
	}
	entries, err := os.ReadDir(path)
	if err != nil {
		return nil, err
	}
	var out []FileEntry
	truncated := false
	for _, de := range entries {
		name := de.Name()
		if !showAll && strings.HasPrefix(name, ".") {
			continue
		}
		if len(out) >= limit {
			truncated = true
			break
		}
		full := filepath.Join(path, name)
		fi, err := os.Lstat(full)
		if err != nil {
			out = append(out, FileEntry{Name: name, Type: "unreadable"})
			continue
		}
		fe := FileEntry{
			Name:  name,
			Type:  modeType(fi.Mode()),
			Mode:  fi.Mode().String(),
			Size:  fi.Size(),
			Mtime: fi.ModTime().Format("2006-01-02 15:04:05"),
		}
		if fi.Mode()&os.ModeSymlink != 0 {
			if tgt, err := os.Readlink(full); err == nil {
				fe.Target = tgt
			}
		}
		out = append(out, fe)
	}
	sort.Slice(out, func(i, j int) bool {
		if (out[i].Type == "dir") != (out[j].Type == "dir") {
			return out[i].Type == "dir"
		}
		return out[i].Name < out[j].Name
	})
	return map[string]interface{}{
		"ok":        true,
		"path":      path,
		"count":     len(out),
		"truncated": truncated,
		"entries":   out,
	}, nil
}

func doFSStat(path string) (map[string]interface{}, error) {
	if path == "" {
		return nil, errors.New("path required")
	}
	if err := checkPathAllowed(path); err != nil {
		return nil, err
	}
	fi, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	res := map[string]interface{}{
		"ok":    true,
		"path":  path,
		"type":  modeType(fi.Mode()),
		"mode":  fi.Mode().String(),
		"size":  fi.Size(),
		"mtime": fi.ModTime().Format("2006-01-02 15:04:05"),
	}
	if realPath, err := filepath.EvalSymlinks(path); err == nil && realPath != path {
		res["realpath"] = realPath
	}
	return res, nil
}

func doFSCat(path string, offset int64, limit int64, asBase64 bool) (map[string]interface{}, error) {
	if path == "" {
		return nil, errors.New("path required")
	}
	if err := checkPathAllowed(path); err != nil {
		return nil, err
	}
	if limit <= 0 {
		limit = defaultCatLimit
	}
	if limit > maxCatLimit {
		limit = maxCatLimit
	}
	if offset < 0 {
		offset = 0
	}

	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	fi, _ := f.Stat()
	if fi != nil && fi.IsDir() {
		return nil, fmt.Errorf("%s is a directory; use ls instead", path)
	}

	var totalSize int64 = -1
	if fi != nil {
		totalSize = fi.Size()
	}

	if offset > 0 {
		if _, err := f.Seek(offset, io.SeekStart); err != nil {
			// /proc 等不可 seek 虚拟文件回退丢弃前 offset 字节
			if _, err2 := io.CopyN(io.Discard, f, offset); err2 != nil && err2 != io.EOF {
				return nil, err2
			}
		}
	}

	// 多读 1 字节用于判断是否截断
	buf, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil {
		return nil, err
	}
	truncated := false
	if int64(len(buf)) > limit {
		truncated = true
		buf = buf[:limit]
	}

	res := map[string]interface{}{
		"ok":         true,
		"path":       path,
		"offset":     offset,
		"bytes_read": len(buf),
		"total_size": totalSize,
		"truncated":  truncated,
	}
	if asBase64 {
		res["encoding"] = "base64"
		res["content_base64"] = base64.StdEncoding.EncodeToString(buf)
	} else {
		res["encoding"] = "utf-8"
		res["content"] = string(buf)
	}
	return res, nil
}

func doFSFind(rootDir, namePattern string, maxDepth, limit int) (map[string]interface{}, error) {
	if rootDir == "" {
		return nil, errors.New("dir required")
	}
	if maxDepth <= 0 || maxDepth > 12 {
		maxDepth = 5
	}
	if limit <= 0 || limit > 1000 {
		limit = 200
	}
	if err := checkPathAllowed(rootDir); err != nil {
		return nil, err
	}
	cleanRoot := filepath.Clean(rootDir)
	rootDepth := strings.Count(cleanRoot, string(os.PathSeparator))
	if cleanRoot == "/" {
		rootDepth = 0
	}

	var matches []string
	truncated := false

	_ = filepath.WalkDir(cleanRoot, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if len(matches) >= limit {
			truncated = true
			return filepath.SkipAll
		}
		curDepth := strings.Count(p, string(os.PathSeparator)) - rootDepth
		if p == cleanRoot {
			curDepth = 0
		}
		if d.IsDir() && curDepth > maxDepth {
			return filepath.SkipDir
		}
		if p == cleanRoot {
			return nil
		}
		if checkPathAllowed(p) != nil {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if namePattern == "" {
			matches = append(matches, p)
		} else {
			if ok, _ := filepath.Match(strings.ToLower(namePattern), strings.ToLower(d.Name())); ok {
				matches = append(matches, p)
			}
		}
		if d.IsDir() && curDepth >= maxDepth {
			return filepath.SkipDir
		}
		return nil
	})

	return map[string]interface{}{
		"ok":        true,
		"root":      cleanRoot,
		"pattern":   namePattern,
		"max_depth": maxDepth,
		"count":     len(matches),
		"truncated": truncated,
		"matches":   matches,
	}, nil
}
