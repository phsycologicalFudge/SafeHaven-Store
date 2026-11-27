package apk

import (
	"archive/zip"
	"bytes"
	"encoding/json"
	"fmt"
	"image"
	_ "image/png"
	"io"
	"path/filepath"

	"github.com/chenhuifeng/androidbinary/v2"
)

type splitApk struct {
	zip   *zip.Reader
	table *androidbinary.TableFile
	data  []byte
}

type xapkManifestFull struct {
	Icon      string `json:"icon"`
	SplitApks []struct {
		File string `json:"file"`
		ID   string `json:"id"`
	} `json:"split_apks"`
}

func (k *Apk) loadContainerExtras(container *zip.Reader) error {
	k.containerZip = container

	entry := zipFileByBaseName(container, "manifest.json")
	if entry == nil {
		return nil
	}
	data, err := readZipEntry(entry)
	if err != nil {
		return err
	}
	var manifest xapkManifestFull
	if err := json.Unmarshal(data, &manifest); err != nil {
		return nil
	}
	k.xapkIcon = manifest.Icon

	for _, split := range manifest.SplitApks {
		if split.ID == "base" {
			continue
		}
		f := zipFileByBaseName(container, filepath.Base(split.File))
		if f == nil {
			continue
		}
		if err := k.loadSplitApk(f); err != nil {
			continue
		}
	}
	return nil
}

func (k *Apk) loadSplitApk(entry *zip.File) error {
	data, err := readZipEntry(entry)
	if err != nil {
		return err
	}
	zr, err := zip.NewReader(bytes.NewReader(data), int64(len(data)))
	if err != nil {
		return err
	}
	if !zipHasFile(zr, "resources.arsc") {
		return fmt.Errorf("split %s has no resources.arsc", entry.Name)
	}
	resData, err := readZipFileFrom(zr, "resources.arsc")
	if err != nil {
		return err
	}
	tf, err := androidbinary.NewTableFile(bytes.NewReader(resData))
	if err != nil {
		return err
	}
	k.splits = append(k.splits, splitApk{zip: zr, table: tf, data: data})
	return nil
}

func (k *Apk) allZipReaders() []*zip.Reader {
	readers := []*zip.Reader{k.zipreader}
	for i := range k.splits {
		readers = append(readers, k.splits[i].zip)
	}
	return readers
}

func (k *Apk) getResource(id androidbinary.ResID, config *androidbinary.ResTableConfig) (interface{}, error) {
	if k.table != nil {
		v, err := k.table.GetResource(id, config)
		if err == nil {
			return v, nil
		}
	}
	for i := range k.splits {
		v, err := k.splits[i].table.GetResource(id, config)
		if err == nil {
			return v, nil
		}
	}
	return nil, fmt.Errorf("androidbinary: entry 0x%04X not found", id.Entry())
}

func (k *Apk) getResourcePathPreferRaster(id androidbinary.ResID, config *androidbinary.ResTableConfig) (string, error) {
	if k.table != nil {
		path, err := k.table.GetResourcePathPreferRaster(id, config)
		if err == nil {
			return path, nil
		}
	}
	for i := range k.splits {
		path, err := k.splits[i].table.GetResourcePathPreferRaster(id, config)
		if err == nil {
			return path, nil
		}
	}
	return "", fmt.Errorf("androidbinary: no raster resource for %s", id)
}

// getResourcePathNearSize prefers a raster close to the display size (not the
// highest-density / largest mipmap). When preferSquare is set, square assets
// win over banner-shaped files that some APKs put under android:icon.
func (k *Apk) getResourcePathNearSize(id androidbinary.ResID, config *androidbinary.ResTableConfig, preferSquare bool, targetW, targetH int) (string, error) {
	candidates := k.listRasterResourcePaths(id, config)
	if len(candidates) == 0 {
		return "", fmt.Errorf("androidbinary: no raster resource for %s", id)
	}

	type scored struct {
		path   string
		aspect float64
		cost   int
	}
	var best *scored
	for _, c := range candidates {
		data, err := k.readZipFile(c.Path)
		if err != nil {
			continue
		}
		cfg, _, err := image.DecodeConfig(bytes.NewReader(data))
		if err != nil || cfg.Width <= 0 || cfg.Height <= 0 {
			continue
		}
		aspect := float64(cfg.Width) / float64(cfg.Height)
		if aspect < 1 {
			aspect = 1 / aspect
		}
		s := scored{
			path:   c.Path,
			aspect: aspect - 1,
			cost:   rasterSizeCost(cfg.Width, cfg.Height, targetW, targetH),
		}
		if best == nil || rasterBetter(s.aspect, s.cost, best.aspect, best.cost, preferSquare) {
			cp := s
			best = &cp
		}
	}
	if best != nil {
		return best.path, nil
	}
	return candidates[0].Path, nil
}

func rasterSizeCost(w, h, tw, th int) int {
	cost := absInt(w-tw) + absInt(h-th)
	// Prefer a source at least as large as the display size, then the closest.
	if w < tw || h < th {
		cost += 100000
	}
	return cost
}

func rasterBetter(aspect float64, cost int, bestAspect float64, bestCost int, preferSquare bool) bool {
	if preferSquare {
		if aspect < bestAspect-0.05 {
			return true
		}
		if absFloat(aspect-bestAspect) > 0.05 {
			return false
		}
	}
	return cost < bestCost
}

func absInt(v int) int {
	if v < 0 {
		return -v
	}
	return v
}

func (k *Apk) listRasterResourcePaths(id androidbinary.ResID, config *androidbinary.ResTableConfig) []androidbinary.RasterResourcePath {
	var out []androidbinary.RasterResourcePath
	seen := map[string]bool{}
	appendUnique := func(paths []androidbinary.RasterResourcePath) {
		for _, p := range paths {
			if seen[p.Path] {
				continue
			}
			seen[p.Path] = true
			out = append(out, p)
		}
	}
	if k.table != nil {
		appendUnique(k.table.ListRasterResourcePaths(id, config))
	}
	for i := range k.splits {
		appendUnique(k.splits[i].table.ListRasterResourcePaths(id, config))
	}
	return out
}

func absFloat(v float64) float64 {
	if v < 0 {
		return -v
	}
	return v
}

func (k *Apk) loadXapkIcon() (image.Image, error) {
	if k.containerZip == nil || k.xapkIcon == "" {
		return nil, newError("no xapk icon")
	}
	data, err := readZipFileFrom(k.containerZip, k.xapkIcon)
	if err != nil {
		return nil, err
	}
	img, _, err := k.decodeRaster(data)
	return img, err
}

func readZipFileFrom(zr *zip.Reader, name string) ([]byte, error) {
	for _, file := range zr.File {
		if file.Name != name {
			continue
		}
		rc, err := file.Open()
		if err != nil {
			return nil, err
		}
		defer rc.Close()
		return io.ReadAll(rc)
	}
	return nil, fmt.Errorf("apk: file %q not found", name)
}
