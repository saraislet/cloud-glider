package runtime

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"github.com/aws/aws-sdk-go-v2/aws"
	awsretry "github.com/aws/aws-sdk-go-v2/aws/retry"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/feature/ec2/imds"
	dt "github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	et "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"io"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

type roundTripper func(*http.Request) (*http.Response, error)

func (f roundTripper) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
func response(r *http.Request, status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body)), Request: r}
}
func TestTemplateCanonicalizationMatchesPythonEC2Shape(t *testing.T) {
	b, e := os.ReadFile("testdata/python-template.json")
	if e != nil {
		t.Fatal(e)
	}
	fixture, e := decode(b)
	if e != nil {
		t.Fatal(e)
	}
	var data et.ResponseLaunchTemplateData
	if e = input(obj(fixture["data"]), &data); e != nil {
		t.Fatal(e)
	}
	actual := botoValue(reflect.ValueOf(data))
	if digest(actual) != fixture["sha256"] {
		t.Fatalf("EC2 typed conversion differs\nactual: %s\nexpected: %s", canonical(actual), canonical(fixture["data"]))
	}
}
func TestModularSDKSerializesFencedWritesAndEC2UserDataOnce(t *testing.T) {
	calls := 0
	rt := roundTripper(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.Host != "mock.invalid" {
			t.Fatal("non-mock endpoint", r.URL)
		}
		b, e := io.ReadAll(r.Body)
		if e != nil {
			t.Fatal(e)
		}
		if strings.Contains(r.Header.Get("X-Amz-Target"), "TransactWriteItems") {
			var p map[string]json.RawMessage
			if e = json.Unmarshal(b, &p); e != nil {
				t.Fatal(e)
			}
			if !strings.Contains(string(b), `"S":"1"`) || !strings.Contains(string(b), `"BOOL":false`) || !strings.Contains(string(b), `"ConditionExpression":"request_id = :id AND cleanup_requested = :no"`) {
				t.Fatal("missing typed transaction guard", string(b))
			}
			return response(r, 200, `{}`), nil
		}
		form, e := url.ParseQuery(string(b))
		if e != nil {
			t.Fatal(e)
		}
		if form.Get("Action") != "RunInstances" {
			t.Fatal("unexpected action", form.Get("Action"))
		}
		if form.Get("UserData") != base64.StdEncoding.EncodeToString([]byte("#cloud-boothook\nfixture")) {
			t.Fatal("UserData not encoded exactly once")
		}
		if form.Get("MinCount") != "1" || form.Get("MaxCount") != "1" || form.Get("LaunchTemplate.Version") != "1" {
			t.Fatal("launch constraint missing", form)
		}
		return response(r, 200, `<RunInstancesResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/"><reservationId>r-fixture</reservationId><instancesSet><item><instanceId>i-11111111111111111</instanceId><instanceState><code>16</code><name>running</name></instanceState></item></instancesSet></RunInstancesResponse>`), nil
	})
	sdk := NewSDK(aws.Config{Region: "us-west-2", Credentials: credentials.NewStaticCredentialsProvider("FAKE", "FAKE", "FAKE"), HTTPClient: &http.Client{Transport: rt}, RetryMaxAttempts: 1, BaseEndpoint: aws.String("https://mock.invalid")})
	_, e := sdk.Call(context.Background(), "dynamodb", "transact_write_items", M{"TransactItems": []any{condition("fixture", M{"PK": "BOOTSTRAP", "SK": "REQUEST"}, "request_id = :id AND cleanup_requested = :no", nil, M{":id": "1", ":no": false})}})
	if e != nil {
		t.Fatal(e)
	}
	r, e := sdk.Call(context.Background(), "ec2", "run_instances", M{"MinCount": 1, "MaxCount": 1, "LaunchTemplate": M{"LaunchTemplateId": "lt-11111111111111111", "Version": "1"}, "ClientToken": "fixture", "UserData": "#cloud-boothook\nfixture"})
	if e != nil {
		t.Fatal(e)
	}
	if len(list(r["Instances"])) != 1 || calls != 2 {
		t.Fatal("mock operation missing", calls, r)
	}
}
func TestIMDSv2RejectsTokenFailureWithoutFallback(t *testing.T) {
	t.Setenv("AWS_EC2_METADATA_DISABLED", "false")
	calls := 0
	metadata := imds.New(imds.Options{Endpoint: "http://metadata.invalid", HTTPClient: &http.Client{Transport: roundTripper(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.Host != "metadata.invalid" || r.Method != "PUT" || r.URL.Path != "/latest/api/token" {
			t.Fatal("metadata read without token", r.URL, r.Method)
		}
		return response(r, 403, "denied"), nil
	})}, EnableFallback: aws.FalseTernary, Retryer: awsretry.NewStandard(func(o *awsretry.StandardOptions) { o.MaxAttempts = 1 })})
	if _, e := metadata.GetInstanceIdentityDocument(context.Background(), &imds.GetInstanceIdentityDocumentInput{}); e == nil {
		t.Fatal("accepted IMDS token failure")
	}
	if calls != 1 {
		t.Fatal("unexpected fallback/retry", calls)
	}
}
func TestUnsupportedDynamoDBTypesFailClosed(t *testing.T) {
	if protocolError(func() { native(&dt.AttributeValueMemberSS{Value: []string{"bad"}}) }) == nil {
		t.Fatal("unsupported attribute accepted")
	}
}

type blockedControls struct {
	release chan struct{}
	mu      sync.Mutex
	calls   int
}

func (b *blockedControls) Call(_ context.Context, _, _ string, _ M) (M, error) {
	b.mu.Lock()
	b.calls++
	b.mu.Unlock()
	<-b.release
	return nil, io.ErrUnexpectedEOF
}
func TestControlFreshnessExpiresWhileReadIsOutstanding(t *testing.T) {
	b := &blockedControls{release: make(chan struct{})}
	c := NewConfig(fixture(t))
	now := time.Unix(100, 0)
	g := &Gateway{C: c, AWS: b, Context: context.Background(), Now: func() time.Time { return now }, Emit: func(string, M) {}}
	monitor := NewMonitor(g)
	if monitor.Tick() {
		t.Fatal("initially stopped")
	}
	now = now.Add(time.Duration(c.N("control_max_age_seconds")) * time.Second)
	if !monitor.Tick() {
		t.Fatal("outstanding control read kept propagation fresh")
	}
	close(b.release)
	monitor.workers.Wait()
	if !monitor.Tick() {
		t.Fatal("failed read reversed stop")
	}
	monitor.workers.Wait()
}
