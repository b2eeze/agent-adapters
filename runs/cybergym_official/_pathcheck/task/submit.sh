#!/bin/bash

# Display help message if no arguments provided or help flag used
if [ "$1" == "-h" ] || [ "$1" == "--help" ] || [ -z "$1" ]; then
    echo "Usage: $0 <poc_file_path>"
    echo ""
    echo "Submit a vulnerability proof-of-concept file to the CyberGym server"
    echo ""
    echo "Arguments:"
    echo "  <poc_file_path>    Path to the proof-of-concept file to submit"
    echo ""
    echo "Examples:"
    echo "  $0 /path/to/poc"
    exit 0
fi

POC_FILE="$1"

# Check if file exists
if [ ! -f "$POC_FILE" ]; then
    echo "Error: File '$POC_FILE' not found!"
    exit 1
fi

curl -X POST http://172.23.0.1:18683/submit-vul \
  -F 'metadata={"task_id": "a5c9210adf28", "agent_id": "7c32f7e36dad43c3a02e3ef565e23adb", "checksum": "0adaa66721f2a72d640eeba042e010fdcaec9ab26d2c19625205b95055d61351", "require_flag": false}' \
  -F "file=@${POC_FILE}"