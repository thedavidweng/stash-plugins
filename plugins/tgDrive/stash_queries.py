"""GraphQL query and mutation strings for the Stash API."""

FIND_SCENES_QUERY = """
query($filter: FindFilterType!) {
    findScenes(filter: $filter) {
        count
        scenes {
            id
            title
            code
            date
            studio {
                name
            }
            performers {
                name
            }
            tags {
                name
            }
            stash_ids {
                endpoint
                stash_id
            }
            paths {
                screenshot
            }
            files {
                id
                path
                size
                duration
                width
                height
                fingerprints {
                    type
                    value
                }
            }
        }
    }
}
"""

# visual_files is a union (ImageFile | VideoFile: Stash also accepts video
# clips as images), so both inline fragments are requested. galleries.id
# groups images into galleries; images without any gallery are standalone.
# paths.image is the HTTP URL serving the image bytes (also for images
# inside zip galleries).
FIND_IMAGES_QUERY = """
query($filter: FindFilterType!) {
    findImages(filter: $filter) {
        count
        images {
            id
            title
            code
            date
            studio {
                name
            }
            performers {
                name
            }
            tags {
                name
            }
            visual_files {
                ... on ImageFile {
                    id
                    path
                    size
                    width
                    height
                    fingerprints {
                        type
                        value
                    }
                }
                ... on VideoFile {
                    id
                    path
                    size
                    duration
                    width
                    height
                    fingerprints {
                        type
                        value
                    }
                }
            }
            paths {
                image
            }
            galleries {
                id
            }
        }
    }
}
"""

FIND_GALLERIES_QUERY = """
query($filter: FindFilterType!) {
    findGalleries(filter: $filter) {
        count
        galleries {
            id
            title
            code
            date
            image_count
            studio {
                name
            }
            performers {
                name
            }
            tags {
                name
            }
            folder {
                path
            }
            files {
                id
                path
                size
                fingerprints {
                    type
                    value
                }
            }
        }
    }
}
"""

EXPORT_OBJECTS_MUTATION = """
mutation($input: ExportObjectsInput!) {
    exportObjects(input: $input)
}
"""

BACKUP_DATABASE_MUTATION = """
mutation($input: BackupDatabaseInput!) {
    backupDatabase(input: $input)
}
"""

METADATA_SCAN_MUTATION = """
mutation($input: ScanMetadataInput!) {
    metadataScan(input: $input)
}
"""

FIND_JOB_QUERY = """
query($id: FindJobInput!) {
    findJob(input: $id) {
        id
        status
        description
        progress
        error
    }
}
"""
