// Checkout Workbench launches the pinned Python application for one user.
package main

import (
	"archive/zip"
	"bufio"
	"bytes"
	"crypto/sha256"
	_ "embed"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
)

// build_desktop.py builds in a clean directory containing only the allowlisted payload.
//
//go:embed runtime.zip
var payload []byte

var version string
var upstreamPin string

func appHome() (string, error) {
	if p := os.Getenv("CHECKOUT_WORKBENCH_HOME"); p != "" {
		if !filepath.IsAbs(p) {
			return "", errors.New("CHECKOUT_WORKBENCH_HOME 需要绝对路径")
		}
		return filepath.Clean(p), nil
	}
	var base string
	if runtime.GOOS == "windows" {
		base = os.Getenv("LOCALAPPDATA")
	}
	if base == "" {
		var err error
		base, err = os.UserConfigDir()
		if err != nil {
			return "", err
		}
	}
	return filepath.Join(base, "CheckoutWorkbench"), nil
}

func runtimeFiles() (map[string][]byte, error) {
	reader, err := zip.NewReader(bytes.NewReader(payload), int64(len(payload)))
	if err != nil {
		return nil, err
	}
	files := map[string][]byte{}
	for _, entry := range reader.File {
		name := entry.Name
		if name == "" || strings.HasPrefix(name, ".") || strings.ContainsAny(name, "/\\:") || files[name] != nil {
			return nil, fmt.Errorf("unexpected payload file %q", name)
		}
		body, err := entry.Open()
		if err != nil {
			return nil, err
		}
		content, err := io.ReadAll(body)
		body.Close()
		if err != nil {
			return nil, err
		}
		files[name] = content
	}
	return files, nil
}

func verifyFiles(dir string, expected map[string][]byte) error {
	for name, content := range expected {
		actual, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			return err
		}
		if !bytes.Equal(actual, content) {
			return fmt.Errorf("运行文件已改变：%s", name)
		}
	}
	return nil
}

func materialize(home string) (string, error) {
	files, err := runtimeFiles()
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(payload)
	parent := filepath.Join(home, "releases")
	dir := filepath.Join(parent, fmt.Sprintf("%s-%x", version, sum[:8]))
	if _, err := os.Stat(dir); err == nil {
		return dir, verifyFiles(dir, files)
	} else if !os.IsNotExist(err) {
		return "", err
	}
	if err := os.MkdirAll(parent, 0700); err != nil {
		return "", err
	}
	stage, err := os.MkdirTemp(parent, ".install-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(stage)
	for name, content := range files {
		if err := os.WriteFile(filepath.Join(stage, name), content, 0600); err != nil {
			return "", err
		}
	}
	// A concurrently started copy may have published the identical payload first.
	if err := os.Rename(stage, dir); err != nil {
		if check := verifyFiles(dir, files); check != nil {
			return "", err
		}
	}
	return dir, verifyFiles(dir, files)
}

func selfTest() error {
	tmp, err := os.MkdirTemp("", "checkout-offline-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	data := filepath.Join(tmp, ".local-data")
	if err := os.Mkdir(data, 0700); err != nil {
		return err
	}
	marker := filepath.Join(data, "fixture")
	if err := os.WriteFile(marker, []byte("preserve"), 0600); err != nil {
		return err
	}
	for i := 0; i < 2; i++ {
		dir, err := materialize(tmp)
		if err != nil {
			return err
		}
		for _, name := range []string{"install_local.py", "run_local.py", "performance.html", "task_profile.py",
			"TaskTimingChart.tsx", "task_timing.css", "test_checkout_e2e.py", "PaymentSettings.tsx",
			"baitiao_config.py", "baitiao_checkout.py", "test_baitiao_checkout.py",
			"order_history.py", "test_order_history.py", "credit_reconcile.py", "credit_followup.py", "task_archive.py"} {
			if _, err := os.Stat(filepath.Join(dir, name)); err != nil {
				return err
			}
		}
	}
	value, err := os.ReadFile(marker)
	if err != nil || string(value) != "preserve" {
		return errors.New("data preservation check failed")
	}
	fmt.Printf("CheckoutWorkbench %s offline self-test passed (%s/%s)\n", version, runtime.GOOS, runtime.GOARCH)
	return nil
}

func venvPython(home string) string {
	deps := filepath.Join(home, "dependencies", upstreamPin)
	if runtime.GOOS == "windows" {
		return filepath.Join(deps, ".venv", "Scripts", "python.exe")
	}
	return filepath.Join(deps, ".venv", "bin", "python")
}

func pythonCommand(home, dir string) ([]string, error) {
	candidates := [][]string{{venvPython(home)}}
	if runtime.GOOS == "windows" {
		candidates = append(candidates, []string{"py", "-3.12"})
	}
	candidates = append(candidates, []string{"python3.12"}, []string{"python3"}, []string{"python"})
	for _, cmd := range candidates {
		probe := exec.Command(cmd[0], append(cmd[1:], "-c", "import sys;sys.exit(sys.version_info[:2] != (3, 12))")...)
		probe.Dir = dir
		if probe.Run() == nil {
			return cmd, nil
		}
	}
	if _, err := exec.LookPath("uv"); err == nil {
		fmt.Println("通过 uv 获取 Python 3.12。")
		return []string{"uv", "run", "--no-project", "--python", "3.12", "python"}, nil
	}
	return nil, errors.New("未找到 Python 3.12。请安装 Python 3.12 或 uv，再打开本程序。https://www.python.org/downloads/")
}

func runChild(command []string, dir string, arguments ...string) error {
	args := append(append([]string{}, command[1:]...), arguments...)
	child := exec.Command(command[0], args...)
	child.Dir = dir
	child.Stdin, child.Stdout, child.Stderr = os.Stdin, os.Stdout, os.Stderr
	return child.Run()
}

func start(mode string) error {
	home, err := appHome()
	if err != nil {
		return err
	}
	if err = os.Setenv("CHECKOUT_WORKBENCH_HOME", home); err != nil {
		return err
	}
	os.Setenv("PYTHONUTF8", "1")
	os.Setenv("PYTHONUNBUFFERED", "1")
	fmt.Printf("Checkout Workbench %s\n用户目录  %s\n", version, home)
	dir, err := materialize(home)
	if err != nil {
		return err
	}
	if mode == "--e2e" {
		interpreter := []string{venvPython(home)}
		if err := runChild(interpreter, dir, "install_local.py", "--check"); err != nil {
			return fmt.Errorf("离线验收需要先执行 --install-only：%w", err)
		}
		return runChild(interpreter, dir, "test_checkout_e2e.py")
	}
	if _, err := exec.LookPath("git"); err != nil {
		return errors.New("缺少 Git，请安装 Git 后重新打开本程序。https://git-scm.com/downloads")
	}
	if _, err := os.Stat(filepath.Join(home, "dependencies", upstreamPin, ".upstream", "Shopping_assistant", "frontend", "dist", "index.html")); os.IsNotExist(err) {
		if _, err := exec.LookPath("npm"); err != nil {
			return errors.New("首次安装需要 Node.js 24.x 或 22.12+ 和 npm。https://nodejs.org/")
		}
	}
	command, err := pythonCommand(home, dir)
	if err != nil {
		return err
	}
	fmt.Println("正在核对固定版本、依赖与浏览器。首次安装需要联网。")
	if err := runChild(command, dir, "install_local.py"); err != nil {
		return err
	}
	if mode == "--install-only" {
		return nil
	}
	return runChild([]string{venvPython(home)}, dir, "run_local.py")
}

func run(args []string) error {
	if len(args) > 1 {
		return errors.New("用法：CheckoutWorkbench [--console | --install-only | --self-test | --e2e | --version]")
	}
	mode := ""
	if len(args) == 1 {
		mode = args[0]
	}
	switch mode {
	case "--version":
		fmt.Println("CheckoutWorkbench", version)
		return nil
	case "--self-test":
		return selfTest()
	case "":
		if runtime.GOOS == "darwin" {
			bin, err := os.Executable()
			if err != nil {
				return err
			}
			script := filepath.Join(filepath.Dir(filepath.Dir(bin)), "Resources", "start.command")
			return exec.Command("/usr/bin/open", "-a", "Terminal", script).Run()
		}
	case "--console", "--e2e", "--install-only":
	default:
		return fmt.Errorf("未知选项 %s", mode)
	}
	return start(mode)
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "Checkout Workbench:", err)
		if len(os.Args) == 1 && runtime.GOOS == "windows" {
			if fi, statErr := os.Stdin.Stat(); statErr == nil && fi.Mode()&os.ModeCharDevice != 0 {
				fmt.Println("请按 Enter 关闭。")
				_, _ = bufio.NewReader(os.Stdin).ReadString('\n')
			}
		}
		var child *exec.ExitError
		if errors.As(err, &child) && child.ExitCode() > 0 {
			os.Exit(child.ExitCode())
		}
		os.Exit(1)
	}
}
