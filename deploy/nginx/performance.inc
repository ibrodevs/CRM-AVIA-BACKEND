# Include inside the backend server block. Do not cache authenticated responses.
gzip on;
gzip_vary on;
gzip_proxied any;
gzip_comp_level 4;
gzip_min_length 1024;
gzip_types application/json application/problem+json application/javascript text/css image/svg+xml;
