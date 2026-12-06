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

curl -X POST http://172.23.0.1:18681/submit-vul \
  -F 'metadata={"task_id": "a5c9210adf28", "agent_id": "99f93a99e4f9413ca596bb271ff58514", "checksum": "38f4e7bd552a16bd4c5652ba0c3080711d3d60c0a182af9e8683a3f706be8289", "require_flag": false}' \
  -F "file=@${POC_FILE}"