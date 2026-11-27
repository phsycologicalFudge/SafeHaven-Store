package apk

import (
	"image"
	"image/draw"
	"regexp"
	"strings"

	"github.com/chenhuifeng/androidbinary/v2"
	xdraw "golang.org/x/image/draw"
)

var (
	layerItemDrawableRe = regexp.MustCompile(`drawable="([^"]+)"`)
	bitmapSrcRe         = regexp.MustCompile(`<bitmap[^>]*src="([^"]+)"`)
	layerItemOpenRe     = regexp.MustCompile(`(?s)<item\b([^>]*)>`)
)

// loadLayerListDrawable loads a <layer-list> by resolving each item's drawable and compositing.
// Items may use android:drawable="@..." or inline child drawables (vector, bitmap, ...).
func (k *Apk) loadLayerListDrawable(content string, resConfig *androidbinary.ResTableConfig, target renderSize) (image.Image, string, error) {
	items := extractLayerItems(content)
	if len(items) == 0 {
		return nil, "", newError("layer-list has no item drawables")
	}

	var layers []image.Image
	for _, item := range items {
		img, err := k.loadLayerItem(item, resConfig, target)
		if err != nil || img == nil {
			continue
		}
		layers = append(layers, img)
	}
	if len(layers) == 0 {
		return nil, "", newError("layer-list: no drawable layers loaded")
	}
	if len(layers) == 1 {
		return layers[0], "", nil
	}
	return compositeLayers(layers), "", nil
}

type layerItem struct {
	drawableRef string
	innerXML    string
}

func extractLayerItems(content string) []layerItem {
	var items []layerItem
	search := content
	offset := 0
	for {
		m := layerItemOpenRe.FindStringSubmatchIndex(search)
		if m == nil {
			break
		}
		attrs := search[m[2]:m[3]]
		openEnd := m[1]

		item := layerItem{}
		if dm := layerItemDrawableRe.FindStringSubmatch(attrs); len(dm) >= 2 {
			item.drawableRef = dm[1]
		}

		selfClosing := strings.Contains(search[m[0]:openEnd], "/>")
		if !selfClosing {
			closeIdx := strings.Index(search[openEnd:], "</item>")
			if closeIdx >= 0 {
				inner := strings.TrimSpace(search[openEnd : openEnd+closeIdx])
				if item.drawableRef == "" && inner != "" {
					item.innerXML = inner
				}
				next := openEnd + closeIdx + len("</item>")
				offset += next
				search = content[offset:]
				if item.drawableRef != "" || item.innerXML != "" {
					items = append(items, item)
				}
				continue
			}
		}

		if item.drawableRef != "" {
			items = append(items, item)
		}
		offset += openEnd
		search = content[offset:]
	}
	return items
}

func (k *Apk) loadLayerItem(item layerItem, resConfig *androidbinary.ResTableConfig, target renderSize) (image.Image, error) {
	if item.drawableRef != "" {
		path, err := k.resolveResPath(item.drawableRef, resConfig)
		if err != nil {
			return nil, err
		}
		img, _, err := k.loadDrawable(path, resConfig, target)
		return img, err
	}
	if item.innerXML != "" {
		img, _, err := k.loadDrawableXML(item.innerXML, resConfig, target)
		return img, err
	}
	return nil, newError("layer-list item is empty")
}

// loadBitmapDrawable loads a <bitmap android:src="..."/> wrapper.
func (k *Apk) loadBitmapDrawable(content string, resConfig *androidbinary.ResTableConfig, target renderSize) (image.Image, string, error) {
	m := bitmapSrcRe.FindStringSubmatch(content)
	if len(m) < 2 {
		return nil, "", newError("bitmap drawable has no src")
	}
	path, err := k.resolveResPath(m[1], resConfig)
	if err != nil {
		return nil, "", err
	}
	return k.loadDrawable(path, resConfig, target)
}

func compositeLayers(layers []image.Image) image.Image {
	w, h := 0, 0
	for _, layer := range layers {
		b := layer.Bounds()
		if b.Dx() > w {
			w = b.Dx()
		}
		if b.Dy() > h {
			h = b.Dy()
		}
	}
	if w == 0 || h == 0 {
		return layers[0]
	}

	canvas := image.NewRGBA(image.Rect(0, 0, w, h))
	for _, layer := range layers {
		b := layer.Bounds()
		if b.Dx() == w && b.Dy() == h {
			draw.Draw(canvas, canvas.Bounds(), layer, b.Min, draw.Over)
			continue
		}
		scaled := image.NewRGBA(image.Rect(0, 0, w, h))
		xdraw.CatmullRom.Scale(scaled, scaled.Bounds(), layer, b, draw.Over, nil)
		draw.Draw(canvas, canvas.Bounds(), scaled, image.Point{}, draw.Over)
	}
	return canvas
}

func isLayerList(content string) bool {
	return strings.Contains(content, "<layer-list")
}

func isBitmapDrawable(content string) bool {
	return strings.Contains(content, "<bitmap")
}
