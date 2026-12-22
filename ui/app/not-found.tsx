import Link from "next/link";

export default function NotFound() {
  return (
    <>
      <h1>Not found</h1>
      <p>This page or request does not exist in the current session.</p>
      <p>
        <Link href="/">Go to the inbox</Link>
      </p>
    </>
  );
}
