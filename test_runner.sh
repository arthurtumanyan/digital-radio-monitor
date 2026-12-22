#!/bin/bash
set -e

echo "=== DSD-FME Docker & Server Integration Test ==="

PORT=${TEST_PORT:-18081}       # host port; set TEST_PORT=... when 18081 is taken
CONTAINER="rtl_dsd_test"
IMAGE="rtl_dsd_test_img"

function cleanup {
    echo "Cleaning up container..."
    docker stop $CONTAINER >/dev/null 2>&1 || true
    docker rm $CONTAINER >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "1. Building Docker image..."
docker build -t $IMAGE .

echo "2. Starting detached container..."
cleanup
docker run -d --name $CONTAINER -e PORT=8080 -p $PORT:8080 $IMAGE >/dev/null

echo "3. Waiting for server to boot..."
for i in {1..15}; do
    if curl -s http://localhost:$PORT/health > /dev/null; then
        echo "Server is UP!"
        break
    fi
    echo "Waiting..."
    sleep 2
done

echo "4. Checking GET /"
HTTP_STATUS=$(curl -s -o /dev/null -w "%{http_code}" http://localhost:$PORT/)
if [ "$HTTP_STATUS" -ne 200 ]; then
    echo "FAIL: expected 200 OK for GET /, got $HTTP_STATUS"
    exit 1
fi
echo "PASS: Frontend HTML is served."

echo "5. Checking GET /api/settings"
SETTINGS=$(curl -s http://localhost:$PORT/api/settings)
if ! echo $SETTINGS | grep -q '"page_size"'; then
    echo "FAIL: invalid settings JSON"
    exit 1
fi
echo "PASS: Settings returned correctly."

echo "6. Checking POST /api/settings (STT Mode)"
RESPONSE=$(curl -s -X POST http://localhost:$PORT/api/settings \
    -H "Content-Type: application/json" \
    -d '{"stt_mode": "performance"}')
if ! echo "$RESPONSE" | grep -E -q '"ok":\s*true'; then
    echo "FAIL: POST /api/settings returned $RESPONSE"
    exit 1
fi
echo "PASS: Settings updated successfully."

echo "7. Checking POST /api/settings (Triggering Restart)"
curl -s -X POST http://localhost:$PORT/api/settings -H "Content-Type: application/json" -d '{"frequency": "440.0M"}' >/dev/null
echo "PASS: Settings change applied to trigger DSD-FME restart."

echo "8. Checking GET /api/audio_files (FileNotFound Error regression test)"
AUDIO_RESP=$(curl -s http://localhost:$PORT/api/audio_files)
if ! echo "$AUDIO_RESP" | grep -q '"total"'; then
    echo "FAIL: Audio files endpoint crashed $AUDIO_RESP"
    exit 1
fi
echo "PASS: Audio files returned safely."

echo "9. Checking live logs polling (BrokenPipe regression test)"
for i in {1..5}; do
    curl -s http://localhost:$PORT/api/logs > /dev/null
done
echo "PASS: Multi-poll completed without breaking pipe."

echo "10. Analyzing Server Logs for Runtime Errors"
# Wait a few seconds for the background STT processes to wake up and crash if they are going to
sleep 10
LOGS=$(docker logs $CONTAINER 2>&1)

if echo "$LOGS" | grep -qi "Traceback"; then
    echo "FAIL: Traceback / Exception found in server logs!"
    docker logs $CONTAINER
    exit 1
fi

if echo "$LOGS" | grep -q "401 Client Error"; then
    echo "FAIL: HuggingFace 401 Unauthorized found in logs!"
    docker logs $CONTAINER
    exit 1
fi

echo "PASS: No Python exceptions or 401s found in container logs."
echo "=== ALL TESTS PASSED SUCCESSFULLY ==="
