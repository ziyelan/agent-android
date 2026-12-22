package main

import (
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/shogo82148/androidbinary/apk"
	_ "modernc.org/sqlite"
)

const lspdConfigDir = "/data/adb/lspd/config"

type ModuleInfo struct {
	Label            string   `json:"label"`
	Package          string   `json:"package"`
	VersionName      string   `json:"version_name"`
	VersionCode      int64    `json:"version_code"`
	Enabled          bool     `json:"enabled"`
	Scope            []string `json:"scope,omitempty"`
	FirstInstallTime string   `json:"first_install_time,omitempty"`
	LastUpdateTime   string   `json:"last_update_time,omitempty"`
	ApkPath          string   `json:"apk_path,omitempty"`
	ApkMtime         string   `json:"apk_mtime,omitempty"`
	Installed        bool     `json:"installed"`
}

type ModulesResponse struct {
	OK                   bool         `json:"ok"`
	Source               string       `json:"source"`
	Count                int          `json:"count"`
	EnabledCount         int          `json:"enabled_count"`
	DBTotalRecords       int          `json:"db_total_records,omitempty"`
	UninstalledInDBCount int          `json:"uninstalled_in_db_count,omitempty"`
	UninstalledInDB      []string     `json:"uninstalled_in_db,omitempty"`
	Modules              []ModuleInfo `json:"modules"`
}

var (
	reVerName  = regexp.MustCompile(`versionName=([^\s\r\n]+)`)
	reVerCode  = regexp.MustCompile(`versionCode=(\d+)`)
	reFirstIns = regexp.MustCompile(`firstInstallTime=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})`)
	reLastUpd  = regexp.MustCompile(`lastUpdateTime=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})`)
	reCodePath = regexp.MustCompile(`codePath=([^\s\r\n]+)`)
)

func getInstalledPackages() map[string]bool {
	out, _, _ := runShell("pm list packages", 6*time.Second)
	res := make(map[string]bool, 512)
	for _, line := range strings.Split(out, "\n") {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "package:") {
			res[strings.TrimPrefix(line, "package:")] = true
		}
	}
	return res
}

func readApkLabelAndVersion(apkPath string) (label string, verName string, verCode int64) {
	defer func() {
		_ = recover()
	}()
	if apkPath == "" {
		return "", "", 0
	}
	pkg, err := apk.OpenFile(apkPath)
	if err != nil {
		return "", "", 0
	}
	defer pkg.Close()

	if l, err := pkg.Label(nil); err == nil {
		label = strings.TrimSpace(l)
	}
	m := pkg.Manifest()
	if vn, err := m.VersionName.String(); err == nil {
		verName = strings.TrimSpace(vn)
	}
	if vc, err := m.VersionCode.Int32(); err == nil {
		verCode = int64(vc)
	}
	return label, verName, verCode
}

func enrichFromDumpsys(info *ModuleInfo) {
	out, _, rc := runShell("dumpsys package "+info.Package, 5*time.Second)
	if rc != 0 || out == "" {
		return
	}
	if m := reVerName.FindStringSubmatch(out); len(m) == 2 {
		info.VersionName = m[1]
	}
	if m := reVerCode.FindStringSubmatch(out); len(m) == 2 {
		if v, err := strconv.ParseInt(m[1], 10, 64); err == nil {
			info.VersionCode = v
		}
	}
	if m := reLastUpd.FindStringSubmatch(out); len(m) == 2 {
		info.LastUpdateTime = m[1]
	}
	// firstInstallTime 可能有 1970-01-01 占位行，取第一个非 1970 的日期
	for _, m := range reFirstIns.FindAllStringSubmatch(out, -1) {
		if len(m) == 2 && !strings.HasPrefix(m[1], "1970-") {
			info.FirstInstallTime = m[1]
			break
		}
	}
	if info.ApkPath == "" {
		if m := reCodePath.FindStringSubmatch(out); len(m) == 2 {
			cand := filepath.Join(m[1], "base.apk")
			if _, err := os.Stat(cand); err == nil {
				info.ApkPath = cand
			}
		}
	}
	if info.ApkPath != "" {
		if _, err := os.Stat(info.ApkPath); err != nil {
			// 数据库里的 apk_path 在 App 升级后随机目录名可能改变，用 dumpsys 的 codePath 修正
			if m := reCodePath.FindStringSubmatch(out); len(m) == 2 {
				cand := filepath.Join(m[1], "base.apk")
				if _, err2 := os.Stat(cand); err2 == nil {
					info.ApkPath = cand
				}
			}
		}
	}
}

func copyFileReadOnly(src, dst string) error {
	b, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	return os.WriteFile(dst, b, 0600)
}

func readLspdDatabase() (map[string]string, map[string]bool, map[string][]string, error) {
	dbSrc := filepath.Join(lspdConfigDir, "modules_config.db")
	if _, err := os.Stat(dbSrc); err != nil {
		return nil, nil, nil, err
	}

	// 只读复制 db + wal + shm 到临时目录再查询，绝不触碰或锁定 LSPosed 活跃数据库
	tmpDir, err := os.MkdirTemp(StateDir, "lspd_ro_*")
	if err != nil {
		return nil, nil, nil, err
	}
	defer os.RemoveAll(tmpDir)

	for _, name := range []string{"modules_config.db", "modules_config.db-wal", "modules_config.db-shm"} {
		src := filepath.Join(lspdConfigDir, name)
		if _, err := os.Stat(src); err == nil {
			_ = copyFileReadOnly(src, filepath.Join(tmpDir, name))
		}
	}

	dbPath := filepath.Join(tmpDir, "modules_config.db")
	db, err := sql.Open("sqlite", dbPath)
	if err != nil {
		return nil, nil, nil, err
	}
	defer db.Close()

	apkPaths := map[string]string{}
	rows, err := db.Query("SELECT module_pkg_name, apk_path FROM modules")
	if err != nil {
		return nil, nil, nil, err
	}
	for rows.Next() {
		var pkg, ap string
		if err := rows.Scan(&pkg, &ap); err == nil && pkg != "" {
			apkPaths[pkg] = ap
		}
	}
	rows.Close()

	enabledMap := map[string]bool{}
	seenUser0 := map[string]bool{}
	sRows, err := db.Query("SELECT module_pkg_name, user_id, enabled FROM modules_state")
	if err == nil {
		for sRows.Next() {
			var pkg string
			var uid, en int
			if err := sRows.Scan(&pkg, &uid, &en); err == nil {
				if uid == 0 {
					enabledMap[pkg] = (en != 0)
					seenUser0[pkg] = true
				} else if !seenUser0[pkg] {
					enabledMap[pkg] = (en != 0)
				}
			}
		}
		sRows.Close()
	}

	scopeMap := map[string][]string{}
	scRows, err := db.Query("SELECT module_pkg_name, app_pkg_name FROM scope")
	if err == nil {
		seenScope := map[string]map[string]bool{}
		for scRows.Next() {
			var modPkg, appPkg string
			if err := scRows.Scan(&modPkg, &appPkg); err == nil && modPkg != "" && appPkg != "" {
				if seenScope[modPkg] == nil {
					seenScope[modPkg] = map[string]bool{}
				}
				if !seenScope[modPkg][appPkg] {
					seenScope[modPkg][appPkg] = true
					scopeMap[modPkg] = append(scopeMap[modPkg], appPkg)
				}
			}
		}
		scRows.Close()
	}
	for k := range scopeMap {
		sort.Strings(scopeMap[k])
	}

	return apkPaths, enabledMap, scopeMap, nil
}

func doListModules(includeUninstalled bool) (ModulesResponse, error) {
	_ = os.MkdirAll(StateDir, 0700)
	installed := getInstalledPackages()

	apkPaths, enabledMap, scopeMap, err := readLspdDatabase()
	if err != nil {
		return ModulesResponse{}, fmt.Errorf("failed to read LSPosed modules_config.db: %w", err)
	}

	var uninstalled []string
	var targets []ModuleInfo

	for pkg, ap := range apkPaths {
		isInst := installed[pkg]
		if !isInst {
			uninstalled = append(uninstalled, pkg)
			if !includeUninstalled {
				continue
			}
		}
		targets = append(targets, ModuleInfo{
			Package:   pkg,
			Enabled:   enabledMap[pkg],
			Scope:     scopeMap[pkg],
			ApkPath:   ap,
			Installed: isInst,
		})
	}
	sort.Strings(uninstalled)

	// 并行补齐每个模块的 dumpsys 版本/更新时间与 APK 显示名
	var wg sync.WaitGroup
	sem := make(chan struct{}, 6)
	for i := range targets {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()

			m := &targets[idx]
			if m.Installed {
				enrichFromDumpsys(m)
				if m.ApkPath != "" {
					if st, err := os.Stat(m.ApkPath); err == nil {
						m.ApkMtime = st.ModTime().Format("2006-01-02 15:04:05")
					}
					lbl, vn, vc := readApkLabelAndVersion(m.ApkPath)
					if lbl != "" {
						m.Label = lbl
					}
					if m.VersionName == "" && vn != "" {
						m.VersionName = vn
					}
					if m.VersionCode == 0 && vc != 0 {
						m.VersionCode = vc
					}
				}
			}
			if m.Label == "" {
				m.Label = m.Package
			}
		}(i)
	}
	wg.Wait()

	// 按 last_update_time 降序排列（最近更新的排最前，方便排查）
	sort.Slice(targets, func(i, j int) bool {
		if targets[i].LastUpdateTime != targets[j].LastUpdateTime {
			return targets[i].LastUpdateTime > targets[j].LastUpdateTime
		}
		return targets[i].Package < targets[j].Package
	})

	enabledCnt := 0
	for _, m := range targets {
		if m.Enabled {
			enabledCnt++
		}
	}

	return ModulesResponse{
		OK:                   true,
		Source:               "lspd_modules_config_db",
		Count:                len(targets),
		EnabledCount:         enabledCnt,
		DBTotalRecords:       len(apkPaths),
		UninstalledInDBCount: len(uninstalled),
		UninstalledInDB:      uninstalled,
		Modules:              targets,
	}, nil
}
