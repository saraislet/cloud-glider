// Package runtime implements the inherited, cycle-fenced EC2 family protocol.
package runtime

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf16"
	"unicode/utf8"
)

type M = map[string]any
type Safety struct{ Code, Detail string }

func (e *Safety) Error() string                  { return e.Code + ": " + e.Detail }
func fail(code, detail string) error             { return &Safety{code, detail} }
func transient(format string, args ...any) error { return fmt.Errorf(format, args...) }

type Transient struct{ Cause error }

func (e *Transient) Error() string { return e.Cause.Error() }
func (e *Transient) Unwrap() error { return e.Cause }

// Typed protocol errors unwind to the cycle boundary before any later mutation.
// Programming panics are not recovered. Concurrent workers capture protocol
// errors and join before the caller proceeds, matching the Python future scope.
func require(ok bool, code, detail string) {
	if !ok {
		panic(&Safety{code, detail})
	}
}
func retry(detail string) { panic(&Transient{fmt.Errorf("%s", detail)}) }
func protocolError(f func()) (err error) {
	defer func() {
		if v := recover(); v != nil {
			switch e := v.(type) {
			case *Safety:
				err = e
			case *Transient:
				err = e
			default:
				panic(v)
			}
		}
	}()
	f()
	return nil
}
func obj(v any) M {
	m, _ := v.(map[string]any)
	if m == nil {
		return M{}
	}
	return m
}
func text(v any) string { s, _ := v.(string); return s }
func truthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	default:
		n, ok := integer(v)
		return !ok || n != 0
	}
}
func integer(v any) (int64, bool) {
	switch n := v.(type) {
	case int:
		return int64(n), true
	case int64:
		return n, true
	case int32:
		return int64(n), true
	case json.Number:
		i, e := n.Int64()
		return i, e == nil
	case float64:
		if n == float64(int64(n)) {
			return int64(n), true
		}
	}
	return 0, false
}
func number(v any) int64 { n, _ := integer(v); return n }
func list(v any) []any {
	switch x := v.(type) {
	case []any:
		return x
	case []string:
		r := make([]any, len(x))
		for i, s := range x {
			r[i] = s
		}
		return r
	}
	return nil
}
func stringsOf(v any) []string {
	r := []string{}
	for _, x := range list(v) {
		r = append(r, text(x))
	}
	return r
}
func equal(a, b any) bool { return bytes.Equal(canonical(a), canonical(b)) }

// Python-compatible canonical JSON is part of the existing configuration and
// timing-receipt contracts (including float .0, exponent thresholds and ASCII).
func canonical(v any) []byte { var b bytes.Buffer; canonicalInto(&b, v); return b.Bytes() }
func canonicalInto(b *bytes.Buffer, v any) {
	switch x := v.(type) {
	case nil:
		b.WriteString("null")
	case bool:
		if x {
			b.WriteString("true")
		} else {
			b.WriteString("false")
		}
	case string:
		var q bytes.Buffer
		e := json.NewEncoder(&q)
		e.SetEscapeHTML(false)
		_ = e.Encode(x)
		for _, r := range strings.TrimSuffix(q.String(), "\n") {
			if r > 127 {
				if r > 0xffff {
					a, z := utf16.EncodeRune(r)
					fmt.Fprintf(b, "\\u%04x\\u%04x", a, z)
				} else {
					fmt.Fprintf(b, "\\u%04x", r)
				}
			} else {
				b.WriteRune(r)
			}
		}
	case map[string]any:
		b.WriteByte('{')
		for i, k := range keys(x) {
			if i > 0 {
				b.WriteByte(',')
			}
			canonicalInto(b, k)
			b.WriteByte(':')
			canonicalInto(b, x[k])
		}
		b.WriteByte('}')
	case []any:
		b.WriteByte('[')
		for i, v := range x {
			if i > 0 {
				b.WriteByte(',')
			}
			canonicalInto(b, v)
		}
		b.WriteByte(']')
	case []string:
		r := make([]any, len(x))
		for i, v := range x {
			r[i] = v
		}
		canonicalInto(b, r)
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) {
			panic("nonfinite canonical number")
		}
		s := strconv.FormatFloat(x, 'e', -1, 64)
		parts := strings.Split(s, "e")
		exponent, _ := strconv.Atoi(parts[1])
		if exponent >= -4 && exponent < 16 {
			s = strconv.FormatFloat(x, 'f', -1, 64)
			if !strings.Contains(s, ".") {
				s += ".0"
			}
		}
		b.WriteString(s)
	case json.Number:
		if strings.ContainsAny(string(x), ".eE") {
			f, e := x.Float64()
			if e != nil {
				panic(e)
			}
			canonicalInto(b, f)
		} else {
			b.WriteString(string(x))
		}
	default:
		if n, ok := integer(v); ok {
			b.WriteString(strconv.FormatInt(n, 10))
		} else {
			panic(fmt.Sprintf("unsupported canonical type %T", v))
		}
	}
}
func digest(v any) string { h := sha256.Sum256(canonical(v)); return hex.EncodeToString(h[:]) }
func clone(v M) M {
	r := M{}
	for k, x := range v {
		r[k] = x
	}
	return r
}
func decode(b []byte) (M, error) {
	if !utf8.Valid(b) {
		return nil, fmt.Errorf("invalid UTF-8")
	}
	var m M
	d := json.NewDecoder(bytes.NewReader(b))
	d.UseNumber()
	if err := d.Decode(&m); err != nil {
		return nil, err
	}
	if m == nil {
		return nil, fmt.Errorf("object required")
	}
	var extra any
	if e := d.Decode(&extra); e != io.EOF {
		return nil, fmt.Errorf("trailing JSON")
	}
	return m, nil
}
func keys(m M) []string {
	r := make([]string, 0, len(m))
	for k := range m {
		r = append(r, k)
	}
	sort.Strings(r)
	return r
}

// botoValue preserves API field names while omitting absent SDK pointer fields.
// EC2-returned template dictionaries are parity-tested against recorded boto JSON.
func botoValue(v reflect.Value) any {
	if !v.IsValid() {
		return nil
	}
	if v.CanInterface() {
		if t, ok := v.Interface().(time.Time); ok {
			return t.UTC().Format(time.RFC3339Nano)
		}
	}
	if v.Kind() == reflect.Pointer || v.Kind() == reflect.Interface {
		if v.IsNil() {
			return nil
		}
		return botoValue(v.Elem())
	}
	switch v.Kind() {
	case reflect.Struct:
		r := M{}
		t := v.Type()
		for i := 0; i < v.NumField(); i++ {
			f := t.Field(i)
			x := v.Field(i)
			if !f.IsExported() || f.Name == "ResultMetadata" {
				continue
			}
			if (x.Kind() == reflect.Pointer || x.Kind() == reflect.Slice || x.Kind() == reflect.Map || x.Kind() == reflect.Interface) && x.IsNil() {
				continue
			}
			if x.Kind() == reflect.String && x.String() == "" {
				continue
			}
			r[f.Name] = botoValue(x)
		}
		return r
	case reflect.Slice, reflect.Array:
		r := make([]any, v.Len())
		for i := range r {
			r[i] = botoValue(v.Index(i))
		}
		return r
	case reflect.Map:
		r := M{}
		it := v.MapRange()
		for it.Next() {
			r[it.Key().String()] = botoValue(it.Value())
		}
		return r
	case reflect.String:
		return v.String()
	case reflect.Bool:
		return v.Bool()
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		return v.Int()
	case reflect.Float32, reflect.Float64:
		return v.Float()
	default:
		return v.Interface()
	}
}
func input(v M, target any) error { return json.Unmarshal(canonical(v), target) }
func nodeKey(path, sk string) M   { return M{"PK": "GEN#" + path, "SK": sk} }
func condition(table string, key M, expression string, names M, values M) M {
	r := M{"TableName": table, "Key": key, "ConditionExpression": expression}
	if len(names) > 0 {
		r["ExpressionAttributeNames"] = names
	}
	if len(values) > 0 {
		r["ExpressionAttributeValues"] = values
	}
	return M{"ConditionCheck": r}
}
func update(table string, key M, expression, guard string, names M, values M) M {
	r := obj(condition(table, key, guard, names, values)["ConditionCheck"])
	r["UpdateExpression"] = expression
	return M{"Update": r}
}
func put(table string, item M, guard string, values M) M {
	r := M{"TableName": table, "Item": item}
	if guard != "" {
		r["ConditionExpression"] = guard
	}
	if len(values) > 0 {
		r["ExpressionAttributeValues"] = values
	}
	return M{"Put": r}
}
func index(name string, i int) string { return name + strconv.Itoa(i) }
func allowedFields(m M, names string) bool {
	set := map[string]bool{}
	for _, k := range strings.Fields(names) {
		set[k] = true
	}
	for k := range m {
		if !set[k] {
			return false
		}
	}
	return true
}
