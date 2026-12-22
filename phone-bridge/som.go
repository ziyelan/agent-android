package main

import (
	"bytes"
	"encoding/base64"
	"errors"
	"image"
	"image/color"
	"image/draw"
	"image/png"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"time"
)

// 5x7 清晰像素字模，支持 'e' 与 '0'-'9'，零外部字体文件依赖
var glyph5x7 = map[rune][7]uint8{
	'e': {0x00, 0x0E, 0x11, 0x1F, 0x10, 0x0E, 0x00},
	'0': {0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E},
	'1': {0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E},
	'2': {0x0E, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1F},
	'3': {0x1F, 0x02, 0x04, 0x06, 0x01, 0x11, 0x0E},
	'4': {0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02},
	'5': {0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E},
	'6': {0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E},
	'7': {0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08},
	'8': {0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E},
	'9': {0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C},
}

func captureRawScreen() (image.Image, error) {
	// 优先尝试 u2 /screenshot/0 HTTP 接口（最快）
	if u2Alive() {
		resp, err := httpClient.Get(U2Endpoint + "/screenshot/0")
		if err == nil {
			defer resp.Body.Close()
			if resp.StatusCode == 200 {
				raw, err2 := io.ReadAll(resp.Body)
				if err2 == nil && len(raw) > 100 {
					if img, _, err3 := image.Decode(bytes.NewReader(raw)); err3 == nil {
						return img, nil
					}
				}
			}
		}
	}
	// 降级：本机 screencap -p
	cmd := exec.Command("/system/bin/screencap", "-p")
	raw, err := cmd.Output()
	if err != nil || len(raw) == 0 {
		return nil, errors.New("screencap failed")
	}
	img, err := png.Decode(bytes.NewReader(raw))
	if err != nil {
		return nil, err
	}
	return img, nil
}

func resizeNearestOrBilinear(src image.Image, newW int) (*image.RGBA, float64) {
	b := src.Bounds()
	sw, sh := b.Dx(), b.Dy()
	if newW <= 0 || sw <= newW {
		dst := image.NewRGBA(image.Rect(0, 0, sw, sh))
		draw.Draw(dst, dst.Bounds(), src, b.Min, draw.Src)
		return dst, 1.0
	}
	scale := float64(newW) / float64(sw)
	nh := int(math.Round(float64(sh) * scale))
	dst := image.NewRGBA(image.Rect(0, 0, newW, nh))
	// 2x2 盒式采样缩放，清晰快速
	for y := 0; y < nh; y++ {
		sy := int(float64(y) / scale)
		if sy >= sh {
			sy = sh - 1
		}
		for x := 0; x < newW; x++ {
			sx := int(float64(x) / scale)
			if sx >= sw {
				sx = sw - 1
			}
			dst.Set(x, y, src.At(b.Min.X+sx, b.Min.Y+sy))
		}
	}
	return dst, scale
}

func drawRectOutline(img *image.RGBA, x1, y1, x2, y2, thickness int, col color.RGBA) {
	for t := 0; t < thickness; t++ {
		for x := x1 + t; x <= x2-t; x++ {
			img.SetRGBA(x, y1+t, col)
			img.SetRGBA(x, y2-t, col)
		}
		for y := y1 + t; y <= y2-t; y++ {
			img.SetRGBA(x1+t, y, col)
			img.SetRGBA(x2-t, y, col)
		}
	}
}

func fillRect(img *image.RGBA, x1, y1, x2, y2 int, col color.RGBA) {
	w, h := img.Bounds().Dx(), img.Bounds().Dy()
	for y := clamp(y1, 0, h-1); y < clamp(y2, 0, h); y++ {
		for x := clamp(x1, 0, w-1); x < clamp(x2, 0, w); x++ {
			img.SetRGBA(x, y, col)
		}
	}
}

func drawGlyphText(img *image.RGBA, x, y, pixelScale int, text string, col color.RGBA) {
	cx := x
	w, h := img.Bounds().Dx(), img.Bounds().Dy()
	for _, r := range text {
		rows, ok := glyph5x7[r]
		if !ok {
			cx += 6 * pixelScale
			continue
		}
		for gy := 0; gy < 7; gy++ {
			row := rows[gy]
			for gx := 0; gx < 5; gx++ {
				if (row>>(4-gx))&1 == 1 {
					for dy := 0; dy < pixelScale; dy++ {
						for dx := 0; dx < pixelScale; dx++ {
							px, py := cx+gx*pixelScale+dx, y+gy*pixelScale+dy
							if px >= 0 && px < w && py >= 0 && py < h {
								img.SetRGBA(px, py, col)
							}
						}
					}
				}
			}
		}
		cx += 6 * pixelScale
	}
}

type rectBox struct{ x1, y1, x2, y2 int }

func rectsOverlap(a, b rectBox) bool {
	return !(a.x2 <= b.x1 || a.x1 >= b.x2 || a.y2 <= b.y1 || a.y1 >= b.y2)
}

type SomOutput struct {
	Path           string          `json:"path"`
	OrigSize       [2]int          `json:"orig_size"`
	ImageSize      [2]int          `json:"image_size"`
	AnnotatedCount int             `json:"annotated_count"`
	ElapsedMs      int64           `json:"elapsed_ms"`
	Snapshot       *SnapshotResult `json:"snapshot,omitempty"`
	Base64PNG      string          `json:"base64_png,omitempty"`
}

func generateSomScreenshot(outPath string, som, refresh, interactiveOnly bool, maxWidth int, includeB64 bool) (SomOutput, error) {
	t0 := time.Now()
	var snap *SnapshotResult
	var nodes []UiNode

	if som {
		if refresh {
			s, err := takeSnapshot(interactiveOnly, false, false)
			if err != nil {
				return SomOutput{}, err
			}
			snap = &s
			nodes = s.Nodes
		} else if st := loadState(); st != nil && len(st.Nodes) > 0 {
			nodes = st.Nodes
		} else {
			s, err := takeSnapshot(interactiveOnly, false, false)
			if err != nil {
				return SomOutput{}, err
			}
			snap = &s
			nodes = s.Nodes
		}
	}

	rawImg, err := captureRawScreen()
	if err != nil {
		return SomOutput{}, err
	}
	origW, origH := rawImg.Bounds().Dx(), rawImg.Bounds().Dy()
	canvas, scale := resizeNearestOrBilinear(rawImg, maxWidth)
	cw, ch := canvas.Bounds().Dx(), canvas.Bounds().Dy()

	if som && len(nodes) > 0 {
		redOutline := color.RGBA{255, 36, 36, 255}
		redFill := color.RGBA{228, 24, 24, 255}
		white := color.RGBA{255, 255, 255, 255}
		pScale := 2
		if cw >= 900 {
			pScale = 3
		}
		var placed []rectBox

		for _, n := range nodes {
			x1 := clamp(int(math.Round(float64(n.Bounds[0])*scale)), 0, cw-2)
			y1 := clamp(int(math.Round(float64(n.Bounds[1])*scale)), 0, ch-2)
			x2 := clamp(int(math.Round(float64(n.Bounds[2])*scale)), x1+1, cw-1)
			y2 := clamp(int(math.Round(float64(n.Bounds[3])*scale)), y1+1, ch-1)

			drawRectOutline(canvas, x1, y1, x2, y2, 2, redOutline)

			tag := n.Ref[1:] // "e1"
			tw := (len(tag)*6 - 1) * pScale
			th := 7 * pScale
			padX, padY := 4, 3
			bw, bh := tw+padX*2, th+padY*2

			tx := clamp(x1, 0, maxInt(0, cw-bw))
			ty := y1
			if y1 >= bh {
				ty = y1 - bh
			}
			for step := 0; step < 5; step++ {
				cand := rectBox{tx, ty, tx + bw, ty + bh}
				hit := false
				for _, r := range placed {
					if rectsOverlap(cand, r) {
						hit = true
						break
					}
				}
				if !hit {
					break
				}
				if tx+bw+2 < x2 && tx+bw*2 < cw {
					tx += bw + 2
				} else if ty+bh+2 < ch {
					ty += bh + 2
				} else {
					break
				}
			}
			placed = append(placed, rectBox{tx, ty, tx + bw, ty + bh})
			fillRect(canvas, tx, ty, tx+bw, ty+bh, redFill)
			drawGlyphText(canvas, tx+padX, ty+padY, pScale, tag, white)
		}
	}

	if outPath == "" {
		_ = os.MkdirAll(StateDir, 0700)
		if som {
			outPath = filepath.Join(StateDir, "som.png")
		} else {
			outPath = filepath.Join(StateDir, "shot.png")
		}
	}
	var pngBuf bytes.Buffer
	if err := png.Encode(&pngBuf, canvas); err != nil {
		return SomOutput{}, err
	}
	if err := os.WriteFile(outPath, pngBuf.Bytes(), 0600); err != nil {
		return SomOutput{}, err
	}

	res := SomOutput{
		Path:           outPath,
		OrigSize:       [2]int{origW, origH},
		ImageSize:      [2]int{cw, ch},
		AnnotatedCount: len(nodes),
		ElapsedMs:      time.Since(t0).Milliseconds(),
		Snapshot:       snap,
	}
	if !som {
		res.AnnotatedCount = 0
	}
	if includeB64 {
		res.Base64PNG = base64.StdEncoding.EncodeToString(pngBuf.Bytes())
	}
	return res, nil
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
