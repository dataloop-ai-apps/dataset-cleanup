# Data Cleanup App

A Dataset Tab App for Cleaning Datasets

## Prerequisites

Before using the app, ensure you have installed an embeddings model into your DDOE datasets. This step is crucial for enabling the similarity check functionality.

## Authentication and Permissions (Trusted App)

The app runs as the **calling user**, not as a shared service user (the former `tab-apps@dataloop.ai` bot, set through `botUserName` in `dataloop.json`, was removed). This is a breaking change from earlier versions: every dataset read, listing, export and execution now requires the user to have the matching permissions on the dataset and its project.

To make this possible `dataloop.json` declares `"trusted": true`. A trusted app is proxied by the platform on its own origin (`/api/v1/apps/<app-name>/panels/<panel-name>/...`), so the browser sends the user's session with every request and the gateway forwards it to the service as `Authorization: Bearer <user JWT>`. Without `trusted: true` the service never receives the user's identity and cannot act on their behalf.

How it is wired:

-   `modules/user_sdk.py` turns the bearer token into an isolated per-user `dtlpy` SDK instance (cached per token until the token expires). It is a copy of dataset-insights' `backend/app/core/user_sdk.py`: refresh it with `tools/fetch_user_sdk.sh` (`--check` reports drift) and do not edit it. `app.py` exposes it as the FastAPI dependency `get_user_sdk` and returns its errors as 401/403. Every identity-carrying call goes through that SDK; the global `dtlpy` module is only used for filters, enums and exceptions.
-   Every route verifies, as the calling user, that the dataset is readable (`verify_dataset_access`, cached for 60 seconds). Exported data is cached per dataset and shared between users, so access is checked before it is served. Users without access get `403`; a missing or expired token gets `401`.
-   `app.py` strips the `/cleanup` panel-name prefix that the platform proxy adds, so routes stay mounted at `/api/...`.
-   The panel is built with relative asset paths (`base: './'` in `vite.config.ts`) and calls the backend with relative URLs (`./api/...`), so it works under the proxy path.

## Overview

The Data Cleanup App offers three main functionalities to help you clean and organize your datasets efficiently:

### 1. Similarity Check

-   **Cluster Similar Images**: Group similar images into clusters based on chosen similarity metrics.
-   **Find Duplicates**: Easily identify and manage duplicate images within your dataset.
-   **Dataset Actions**: Perform various dataset actions on the clustered or duplicate images, such as deletion or categorization.

### 2. Anomaly Detection

-   **Identify Unique Images**: Detect images that are significantly different from others in the dataset.
-   **Find Outliers**: Discover images that don't fit the general patterns in your dataset.
-   **Dataset Actions**: Review and manage anomalous images to ensure dataset consistency.

### 3. Darkness/Brightness Detection

-   **Identify Bright Images**: Detect and list images with high brightness levels.
-   **Identify Dark Images**: Detect and list images with low brightness levels.
-   **Dataset Actions**: Take necessary actions on bright or dark images to improve dataset quality.

### 4. Blurriness/Sharpness Detection

-   **Identify Blurred Images**: Detect images that are out of focus or blurred.
-   **Identify Sharp Images**: Detect images that are clear and well-focused.
-   **Dataset Actions**: Manage blurred or sharp images accordingly to ensure dataset integrity.

With these functionalities, the Data Cleanup App simplifies the process of maintaining high-quality datasets, making it an essential tool for any data-driven project.

## Technical Details: Similarity and Anomaly Detection

### Similarity Calculation

The similarity detection uses a hierarchical navigable small world (HNSW) index from the FAISS library for efficient similarity search. Here's how it works:

1. Feature vectors are normalized using L2 normalization to ensure all vectors have unit length
2. An HNSW index is created with the following parameters:
    - 32 connections per layer
    - Absolute inner product metric for similarity measurement
    - efSearch parameter of 50 for search accuracy/speed tradeoff
3. For each feature vector, the 150-nearest neighbors are found
4. Clusters are formed by grouping vectors that have similarity scores above the specified threshold
5. Clusters are sorted by size and filtered to only include clusters with the minimum required size
6. Items that have already been assigned to a cluster are excluded from subsequent clusters to avoid overlap

### Anomaly Detection

Anomalies are detected using a distance-based approach:

1. The same HNSW index and normalized vectors are used as in similarity detection
2. For each vector, its distance to its nearest neighbor is calculated
3. Items are considered anomalous if their distance to their nearest neighbor is greater than the specified threshold
4. This effectively identifies vectors that are "isolated" in the feature space, indicating unusual or unique items
