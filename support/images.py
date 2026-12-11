from payments.manual import ProofProblem, clean_proof


class ChatImageProblem(ValueError):
    pass


def clean_chat_image(upload):
    """Photos only (no PDFs), re-encoded to JPEG so nothing but pixels is stored."""
    upload.seek(0)
    if upload.read(5) == b"%PDF-":
        raise ChatImageProblem("Please send a photo or screenshot (JPG or PNG).")
    upload.seek(0)
    try:
        cleaned = clean_proof(upload)
    except ProofProblem as exc:
        raise ChatImageProblem(str(exc).replace("transfer receipt", "photo").replace(" or a PDF receipt", "")) from exc
    cleaned.name = "photo.jpg"
    return cleaned
