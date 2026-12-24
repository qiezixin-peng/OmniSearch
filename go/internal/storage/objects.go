package storage

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

type ObjectStore interface {
	PutText(ctx context.Context, key, content, contentType string) (string, error)
	Root() string
}

type LocalObjectStore struct {
	root string
}

func NewLocalObjectStore(root string) (*LocalObjectStore, error) {
	abs, err := filepath.Abs(root)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(abs, 0o755); err != nil {
		return nil, err
	}
	return &LocalObjectStore{root: abs}, nil
}

func (s *LocalObjectStore) Root() string { return s.root }

func (s *LocalObjectStore) PutText(_ context.Context, key, content, _ string) (string, error) {
	cleaned := filepath.FromSlash(strings.TrimLeft(key, "/"))
	target := filepath.Join(s.root, cleaned)
	rel, err := filepath.Rel(s.root, target)
	if err != nil || strings.HasPrefix(rel, "..") {
		return "", fmt.Errorf("object key escapes store root: %s", key)
	}
	root, err := os.OpenRoot(s.root)
	if err != nil {
		return "", err
	}
	defer root.Close()
	if err := root.MkdirAll(filepath.Dir(rel), 0o755); err != nil {
		return "", err
	}
	if err := root.WriteFile(rel, []byte(content), 0o644); err != nil {
		return "", err
	}
	u := url.URL{Scheme: "file", Path: filepath.ToSlash(target)}
	if len(target) >= 2 && target[1] == ':' {
		u.Path = "/" + filepath.ToSlash(target)
	}
	return u.String(), nil
}

// S3ObjectStore performs lightweight AWS SigV4 PUT without pulling aws-sdk-go-v2.
type S3ObjectStore struct {
	bucket    string
	endpoint  string
	accessKey string
	secretKey string
	region    string
	client    *http.Client
}

func NewS3ObjectStore(bucket, endpoint, accessKey, secretKey, region string) *S3ObjectStore {
	if region == "" {
		region = "us-east-1"
	}
	return &S3ObjectStore{
		bucket:    bucket,
		endpoint:  strings.TrimRight(endpoint, "/"),
		accessKey: accessKey,
		secretKey: secretKey,
		region:    region,
		client:    &http.Client{Timeout: 30 * time.Second},
	}
}

func (s *S3ObjectStore) Root() string { return "" }

func (s *S3ObjectStore) PutText(ctx context.Context, key, content, contentType string) (string, error) {
	key = strings.TrimLeft(key, "/")
	base := s.endpoint
	if base == "" {
		base = fmt.Sprintf("https://%s.s3.%s.amazonaws.com", s.bucket, s.region)
	} else {
		base = fmt.Sprintf("%s/%s", base, s.bucket)
	}
	target := fmt.Sprintf("%s/%s", base, key)
	body := []byte(content)
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, target, bytes.NewReader(body))
	if err != nil {
		return "", err
	}
	if contentType == "" {
		contentType = "text/markdown; charset=utf-8"
	}
	req.Header.Set("Content-Type", contentType)
	if s.accessKey != "" && s.secretKey != "" {
		signS3V4(req, body, s.accessKey, s.secretKey, s.region)
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 {
		return "", fmt.Errorf("s3 PUT %s returned status %d", target, resp.StatusCode)
	}
	return fmt.Sprintf("s3://%s/%s", s.bucket, key), nil
}

func signS3V4(req *http.Request, body []byte, accessKey, secretKey, region string) {
	now := time.Now().UTC()
	amzDate := now.Format("20060102T150405Z")
	dateStamp := now.Format("20060102")
	sum := sha256.Sum256(body)
	payloadHash := hex.EncodeToString(sum[:])
	req.Header.Set("x-amz-date", amzDate)
	req.Header.Set("x-amz-content-sha256", payloadHash)
	canonicalHeaders := fmt.Sprintf("host:%s\nx-amz-content-sha256:%s\nx-amz-date:%s\n", req.URL.Host, payloadHash, amzDate)
	signedHeaders := "host;x-amz-content-sha256;x-amz-date"
	canonicalRequest := strings.Join([]string{
		req.Method, req.URL.EscapedPath(), req.URL.RawQuery, canonicalHeaders, signedHeaders, payloadHash,
	}, "\n")
	crHash := sha256.Sum256([]byte(canonicalRequest))
	scope := fmt.Sprintf("%s/%s/s3/aws4_request", dateStamp, region)
	stringToSign := strings.Join([]string{"AWS4-HMAC-SHA256", amzDate, scope, hex.EncodeToString(crHash[:])}, "\n")
	kDate := hmacSHA256([]byte("AWS4"+secretKey), dateStamp)
	kRegion := hmacSHA256(kDate, region)
	kService := hmacSHA256(kRegion, "s3")
	kSigning := hmacSHA256(kService, "aws4_request")
	sig := hex.EncodeToString(hmacSHA256(kSigning, stringToSign))
	req.Header.Set("Authorization", fmt.Sprintf("AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s", accessKey, scope, signedHeaders, sig))
}

func hmacSHA256(key []byte, data string) []byte {
	h := hmac.New(sha256.New, key)
	h.Write([]byte(data))
	return h.Sum(nil)
}
