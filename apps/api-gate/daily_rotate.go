package main

import (
	"compress/gzip"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// dailyRotateTimeFormat is the date layout appended to rolled-over log files.
const dailyRotateTimeFormat = "2006-01-02"

// dailyRotateWriter writes log lines to a fixed "active" file and, when the
// day changes, moves the previous day's content into a gzip-compressed file.
//
// Layout on disk:
//
//	logs/api-gate.log                <- today's live log (tail -f this)
//	logs/api-gate.log.2026-11-14.gz  <- compressed history
//	logs/api-gate.log.2026-11-13.gz
type dailyRotateWriter struct {
	mu   sync.Mutex
	path string   // active log file path, e.g. logs/api-gate.log
	file *os.File // currently open active file
	day  string   // date (YYYY-MM-DD) the active file belongs to
}

// newDailyRotateWriter creates the log directory if needed, rolls over any
// stale active file left by a previous run, and opens the active file in
// append mode.
func newDailyRotateWriter(path string) (*dailyRotateWriter, error) {
	if dir := filepath.Dir(path); dir != "." && dir != "" {
		if err := os.MkdirAll(dir, 0755); err != nil {
			return nil, fmt.Errorf("create log directory: %w", err)
		}
	}

	w := &dailyRotateWriter{path: path}

	// If an active file already exists from a previous run on an earlier day,
	// roll it over first so today's log always starts fresh (keyed by the
	// file's own modification time).
	if fi, err := os.Stat(path); err == nil && fi.Size() > 0 {
		fileDay := fi.ModTime().Format(dailyRotateTimeFormat)
		if fileDay != time.Now().Format(dailyRotateTimeFormat) {
			if err := w.rolloverTo(fileDay); err != nil {
				return nil, err
			}
		}
	}

	if err := w.open(); err != nil {
		return nil, err
	}
	return w, nil
}

// open opens (or reopens) the active log file in append mode.
func (w *dailyRotateWriter) open() error {
	f, err := os.OpenFile(w.path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0644)
	if err != nil {
		return fmt.Errorf("open log file %s: %w", w.path, err)
	}
	w.file = f
	w.day = time.Now().Format(dailyRotateTimeFormat)
	return nil
}

// Write implements io.Writer. It rolls over to a new file when the day changes.
func (w *dailyRotateWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()

	today := time.Now().Format(dailyRotateTimeFormat)
	if w.file == nil {
		if err := w.open(); err != nil {
			return 0, err
		}
	} else if today != w.day {
		if err := w.rolloverTo(w.day); err != nil {
			return 0, err
		}
		if err := w.open(); err != nil {
			return 0, err
		}
	}

	return w.file.Write(p)
}

// rolloverTo closes the active file, compresses it into a sibling file named
// "<path>.<day>.gz", and removes the uncompressed original.
func (w *dailyRotateWriter) rolloverTo(day string) error {
	if w.file != nil {
		if err := w.file.Close(); err != nil {
			return fmt.Errorf("close active log: %w", err)
		}
		w.file = nil
	}

	if _, err := os.Stat(w.path); err != nil {
		if os.IsNotExist(err) {
			return nil // nothing to roll over
		}
		return err
	}

	gzPath := w.path + "." + day + ".gz"
	if err := gzipFile(w.path, gzPath); err != nil {
		return err
	}
	return os.Remove(w.path)
}

// Close implements io.Closer.
func (w *dailyRotateWriter) Close() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.file != nil {
		err := w.file.Close()
		w.file = nil
		return err
	}
	return nil
}

// gzipFile compresses src into dst using gzip.
func gzipFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return fmt.Errorf("open source for compression: %w", err)
	}
	defer in.Close()

	out, err := os.OpenFile(dst, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0644)
	if err != nil {
		return fmt.Errorf("create compressed file: %w", err)
	}

	gz := gzip.NewWriter(out)
	if _, err := io.Copy(gz, in); err != nil {
		gz.Close()
		out.Close()
		return fmt.Errorf("compress log: %w", err)
	}
	if err := gz.Close(); err != nil {
		out.Close()
		return fmt.Errorf("finalize gzip: %w", err)
	}
	if err := out.Close(); err != nil {
		return fmt.Errorf("close compressed file: %w", err)
	}
	return nil
}
