package runtime

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/cloudwatch"
	"github.com/aws/aws-sdk-go-v2/service/cloudwatchlogs"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	dt "github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	"github.com/aws/aws-sdk-go-v2/service/lambda"
	"github.com/aws/smithy-go"
	"reflect"
	"strconv"
	"time"
)

type Caller interface {
	Call(context.Context, string, string, M) (M, error)
}
type SDK struct {
	EC2    *ec2.Client
	DDB    *dynamodb.Client
	Lambda *lambda.Client
	CW     *cloudwatch.Client
	Logs   *cloudwatchlogs.Client
}

func NewSDK(c aws.Config) *SDK {
	return &SDK{ec2.NewFromConfig(c), dynamodb.NewFromConfig(c), lambda.NewFromConfig(c), cloudwatch.NewFromConfig(c), cloudwatchlogs.NewFromConfig(c)}
}
func errorCode(e error) string {
	var a smithy.APIError
	if errors.As(e, &a) {
		return a.ErrorCode()
	}
	return "TransportError"
}
func av(v any) dt.AttributeValue {
	switch x := v.(type) {
	case nil:
		return &dt.AttributeValueMemberNULL{Value: true}
	case string:
		return &dt.AttributeValueMemberS{Value: x}
	case bool:
		return &dt.AttributeValueMemberBOOL{Value: x}
	case float64:
		return &dt.AttributeValueMemberN{Value: string(canonical(x))}
	case json.Number:
		return &dt.AttributeValueMemberN{Value: string(x)}
	case map[string]any:
		return &dt.AttributeValueMemberM{Value: avmap(x)}
	case []any:
		r := make([]dt.AttributeValue, len(x))
		for i, v := range x {
			r[i] = av(v)
		}
		return &dt.AttributeValueMemberL{Value: r}
	case []string:
		r := make([]dt.AttributeValue, len(x))
		for i, v := range x {
			r[i] = av(v)
		}
		return &dt.AttributeValueMemberL{Value: r}
	default:
		if n, ok := integer(v); ok {
			return &dt.AttributeValueMemberN{Value: strconv.FormatInt(n, 10)}
		}
		panic(fmt.Sprintf("unsupported DynamoDB value %T", v))
	}
}
func avmap(m M) map[string]dt.AttributeValue {
	r := map[string]dt.AttributeValue{}
	for k, v := range m {
		r[k] = av(v)
	}
	return r
}
func native(v dt.AttributeValue) any {
	switch x := v.(type) {
	case *dt.AttributeValueMemberS:
		return x.Value
	case *dt.AttributeValueMemberBOOL:
		return x.Value
	case *dt.AttributeValueMemberN:
		n, e := strconv.ParseInt(x.Value, 10, 64)
		if e == nil {
			return n
		}
		f, e := strconv.ParseFloat(x.Value, 64)
		if e != nil {
			retry("invalid DynamoDB number")
		}
		return f
	case *dt.AttributeValueMemberNULL:
		return nil
	case *dt.AttributeValueMemberM:
		return nativeMap(x.Value)
	case *dt.AttributeValueMemberL:
		r := make([]any, len(x.Value))
		for i, v := range x.Value {
			r[i] = native(v)
		}
		return r
	default:
		retry("unsupported DynamoDB attribute type")
		return nil
	}
}
func nativeMap(m map[string]dt.AttributeValue) M {
	r := M{}
	for k, v := range m {
		r[k] = native(v)
	}
	return r
}
func names(v any) map[string]string {
	r := map[string]string{}
	for k, v := range obj(v) {
		r[k] = text(v)
	}
	if len(r) == 0 {
		return nil
	}
	return r
}
func values(v any) map[string]dt.AttributeValue {
	r := avmap(obj(v))
	if len(r) == 0 {
		return nil
	}
	return r
}

func (s *SDK) Call(ctx context.Context, service, operation string, p M) (M, error) {
	var out any
	var err error
	switch service + "." + operation {
	case "dynamodb.get_item":
		r, e := s.DDB.GetItem(ctx, &dynamodb.GetItemInput{TableName: aws.String(text(p["TableName"])), Key: avmap(obj(p["Key"])), ConsistentRead: aws.Bool(true)})
		if e != nil {
			return nil, e
		}
		return M{"Item": nativeMap(r.Item)}, nil
	case "dynamodb.transact_get_items":
		items := []dt.TransactGetItem{}
		for _, v := range list(p["TransactItems"]) {
			g := obj(obj(v)["Get"])
			items = append(items, dt.TransactGetItem{Get: &dt.Get{TableName: aws.String(text(g["TableName"])), Key: avmap(obj(g["Key"]))}})
		}
		r, e := s.DDB.TransactGetItems(ctx, &dynamodb.TransactGetItemsInput{TransactItems: items})
		if e != nil {
			return nil, e
		}
		responses := []any{}
		for _, v := range r.Responses {
			responses = append(responses, M{"Item": nativeMap(v.Item)})
		}
		return M{"Responses": responses}, nil
	case "dynamodb.transact_write_items":
		items := []dt.TransactWriteItem{}
		for _, v := range list(p["TransactItems"]) {
			m := obj(v)
			item := dt.TransactWriteItem{}
			if x, ok := m["ConditionCheck"]; ok {
				q := obj(x)
				item.ConditionCheck = &dt.ConditionCheck{TableName: aws.String(text(q["TableName"])), Key: avmap(obj(q["Key"])), ConditionExpression: aws.String(text(q["ConditionExpression"])), ExpressionAttributeNames: names(q["ExpressionAttributeNames"]), ExpressionAttributeValues: values(q["ExpressionAttributeValues"])}
			}
			if x, ok := m["Put"]; ok {
				q := obj(x)
				item.Put = &dt.Put{TableName: aws.String(text(q["TableName"])), Item: avmap(obj(q["Item"])), ExpressionAttributeNames: names(q["ExpressionAttributeNames"]), ExpressionAttributeValues: values(q["ExpressionAttributeValues"])}
				if text(q["ConditionExpression"]) != "" {
					item.Put.ConditionExpression = aws.String(text(q["ConditionExpression"]))
				}
			}
			if x, ok := m["Update"]; ok {
				q := obj(x)
				item.Update = &dt.Update{TableName: aws.String(text(q["TableName"])), Key: avmap(obj(q["Key"])), UpdateExpression: aws.String(text(q["UpdateExpression"])), ConditionExpression: aws.String(text(q["ConditionExpression"])), ExpressionAttributeNames: names(q["ExpressionAttributeNames"]), ExpressionAttributeValues: values(q["ExpressionAttributeValues"])}
			}
			if item.Put == nil && item.Update == nil && item.ConditionCheck == nil {
				return nil, fmt.Errorf("unknown transaction operation")
			}
			items = append(items, item)
		}
		out, err = s.DDB.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{TransactItems: items})
	case "ec2.describe_instances":
		var in ec2.DescribeInstancesInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.EC2.DescribeInstances(ctx, &in)
	case "ec2.describe_launch_template_versions":
		var in ec2.DescribeLaunchTemplateVersionsInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.EC2.DescribeLaunchTemplateVersions(ctx, &in)
	case "ec2.describe_images":
		var in ec2.DescribeImagesInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.EC2.DescribeImages(ctx, &in)
	case "ec2.run_instances":
		q := clone(p)
		if u, ok := q["UserData"]; ok {
			q["UserData"] = base64.StdEncoding.EncodeToString([]byte(text(u)))
		}
		var in ec2.RunInstancesInput
		if e := input(q, &in); e != nil {
			return nil, e
		}
		out, err = s.EC2.RunInstances(ctx, &in)
	case "ec2.terminate_instances":
		var in ec2.TerminateInstancesInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.EC2.TerminateInstances(ctx, &in)
	case "cloudwatch.describe_alarms":
		var in cloudwatch.DescribeAlarmsInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.CW.DescribeAlarms(ctx, &in)
	case "cloudwatch.put_metric_alarm":
		var in cloudwatch.PutMetricAlarmInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.CW.PutMetricAlarm(ctx, &in)
	case "cloudwatch.delete_alarms":
		var in cloudwatch.DeleteAlarmsInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.CW.DeleteAlarms(ctx, &in)
	case "lambda.invoke":
		var in lambda.InvokeInput
		q := clone(p)
		q["Payload"] = base64.StdEncoding.EncodeToString(canonical(p["Payload"]))
		if e := input(q, &in); e != nil {
			return nil, e
		}
		out, err = s.Lambda.Invoke(ctx, &in)
	case "logs.create_log_stream":
		var in cloudwatchlogs.CreateLogStreamInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.Logs.CreateLogStream(ctx, &in)
	case "logs.put_log_events":
		var in cloudwatchlogs.PutLogEventsInput
		if e := input(p, &in); e != nil {
			return nil, e
		}
		out, err = s.Logs.PutLogEvents(ctx, &in)
	default:
		return nil, fmt.Errorf("unsupported AWS operation %s.%s", service, operation)
	}
	if err != nil {
		return nil, err
	}
	r := obj(botoValue(reflect.ValueOf(out)))
	return r, nil
}

// timedCall never turns ambiguous transport failures into successful mutations.
func timedCall(ctx context.Context, c Caller, service, operation string, p M, emit func(string, M)) (M, error) {
	started := time.Now()
	out, e := c.Call(ctx, service, operation, p)
	outcome := "PASSED"
	var code any
	if e != nil {
		code = errorCode(e)
		outcome = "AWS_ERROR"
		if code == "TransportError" {
			outcome = "TRANSPORT_ERROR"
		}
		if ctx.Err() != nil {
			outcome = "INTERRUPTED"
			code = "ContextCanceled"
		}
	}
	emit("api_timing", M{"service": service, "operation": operation, "duration_seconds": rounded(time.Since(started)), "outcome": outcome, "error_code": code, "dry_run": p["DryRun"] == true})
	return out, e
}
